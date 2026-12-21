"""Academic prose sentence metrics, direct-quote extraction, and content hashing."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

# Single-letter scholarly abbreviations that are strictly lowercase ("p. 86", "c. 1700",
# "v. Leibniz", "n. 4") and gated on following digits/lowercase/case-names so mathematical
# or logical variables ("Consider point p. It...", "Consider point P. It...") split cleanly.
LOWERCASE_SINGLE_LETTER_ABBREVS: frozenset[str] = frozenset({"p", "c", "v", "n"})

# Unambiguous non-word introductory cues and titles that never end a sentence when followed
# by another token (including a capitalized name, citation, or noun phrase).
STRICT_NONTERMINAL_ABBREVS: frozenset[str] = frozenset(
    {
        "e.g",
        "i.e",
        "cf",
        "viz",
        "vs",
        "s.v",
        "q.v",
        "n.b",
        "dr",
        "prof",
        "mr",
        "mrs",
        "mx",
        "dept",
        "univ",
    }
)

# Exact-case titles ("St. Thomas", "Mt. Olympus", "Ms. Anscombe") that precede proper names,
# kept distinct from lowercase "ms." (manuscript/milliseconds).
CAPITALIZED_TITLE_ABBREVS: frozenset[str] = frozenset({"St", "Mt", "Ms"})

# Non-word bibliographic locators ("pp. 21-23", "Vol. II", "Bk. I", "Ch. 3", "eq. (4)").
NONWORD_LOCATOR_ABBREVS: frozenset[str] = frozenset(
    {
        "pp",
        "vol",
        "vols",
        "ch",
        "chs",
        "bk",
        "bks",
        "eq",
        "eqs",
        "fn",
        "fns",
        "nn",
        "ca",
        "fl",
        "approx",
    }
)

# Real-word or ambiguous abbreviations ("no. 4", "Art. IV", "par. 12", "app. B", "ms. 14",
# "sec. 2", "fig. 1", "op. cit.") that CAN end ordinary English sentences ("The answer is no.",
# "...in art.") and therefore suppress sentence breaks only before numbers/numerals/lowercase.
AMBIGUOUS_WORD_ABBREVS: frozenset[str] = frozenset(
    {
        "no",
        "nos",
        "art",
        "arts",
        "par",
        "paras",
        "app",
        "apps",
        "ms",
        "mss",
        "pt",
        "pts",
        "sec",
        "secs",
        "sect",
        "sects",
        "fig",
        "figs",
        "chap",
        "chaps",
        "op",
        "loc",
        "sc",
    }
)

# Bibliographic/editorial roles ("ed. J. Earman", "2nd rev. ed., p. 5", "trans. N. Kemp Smith")
# that can also end a sentence when followed by a capitalized sentence starter ("...3rd ed. However...").
EDITORIAL_ABBREVS: frozenset[str] = frozenset(
    {
        "ed",
        "eds",
        "trans",
        "tr",
        "rev",
        "repr",
        "supp",
        "suppl",
    }
)

# Abbreviations that normally appear mid-sentence ("Earman et al. (1987) argue...",
# "ibid. (p. 52)", "points, etc., are...") but CAN end a sentence if followed by
# whitespace + an uppercase sentence starter ("... Earman et al. However, ...").
CONTEXTUAL_ABBREVS: frozenset[str] = frozenset(
    {
        "etc",
        "al",
        "ibid",
        "cit",
        "id",
        "ead",
        "jr",
        "sr",
        "inc",
        "ltd",
        "co",
        "corp",
        "ph.d",
        "d.phil",
        "b.a",
        "m.a",
    }
)

# Words preceding a single capital initial ("by T. Maudlin", "ed. J. Earman") indicating an author initial.
INITIAL_PRECEDING_CUES: frozenset[str] = frozenset(
    {
        "by",
        "see",
        "cf",
        "and",
        "or",
        "with",
        "from",
        "for",
        "against",
        "after",
        "following",
        "pace",
        "contra",
        "in",
        "as",
        "unlike",
        "like",
        "ed",
        "eds",
        "trans",
        "tr",
    }
)

# Common sentence-opening function words that distinguish "Consider point P. It lies on M."
# from "W. V. O. Quine argues..."
SENTENCE_STARTER_WORDS: frozenset[str] = frozenset(
    {
        "A",
        "An",
        "The",
        "This",
        "That",
        "These",
        "Those",
        "I",
        "It",
        "Its",
        "They",
        "Their",
        "Them",
        "We",
        "Our",
        "He",
        "His",
        "She",
        "Her",
        "One",
        "Each",
        "Every",
        "All",
        "Some",
        "No",
        "None",
        "Any",
        "Such",
        "Both",
        "Neither",
        "Either",
        "However",
        "Moreover",
        "Furthermore",
        "Therefore",
        "Thus",
        "Hence",
        "Yet",
        "But",
        "And",
        "Or",
        "Nor",
        "So",
        "For",
        "If",
        "Unless",
        "When",
        "Whenever",
        "Where",
        "Whereas",
        "While",
        "Whilst",
        "Although",
        "Though",
        "Even",
        "Because",
        "Since",
        "Once",
        "In",
        "On",
        "At",
        "By",
        "To",
        "From",
        "With",
        "Without",
        "Within",
        "Under",
        "Over",
        "Across",
        "Through",
        "Against",
        "Despite",
        "Given",
        "According",
        "Suppose",
        "Assume",
        "Consider",
        "Let",
        "Note",
        "Notice",
        "Recall",
        "Indeed",
        "Instead",
        "Rather",
        "Nevertheless",
        "Nonetheless",
        "Consequently",
        "Accordingly",
        "Specifically",
        "Particularly",
        "First",
        "Second",
        "Third",
        "Finally",
        "Next",
        "Here",
        "There",
        "Now",
        "Then",
        "Still",
        "Why",
        "What",
        "How",
        "Whether",
        "Perhaps",
        "Clearly",
        "Similarly",
        "Likewise",
        "Conversely",
        "Otherwise",
    }
)

MID_SENTENCE_CONTINUATION_CHARS: frozenset[str] = frozenset(
    {",", ";", ":", "\u2014", "\u2013", "-", "(", "["}
)
CLOSING_TRAILERS: frozenset[str] = frozenset({'"', "'", "\u201d", "\u2019", ")", "]", "}"})
OPENING_LEADERS: frozenset[str] = frozenset({'"', "'", "\u201c", "\u2018", "(", "[", "{"})

_ALPHA_DOTTED_TOKEN_RE = re.compile(r"^[A-Za-z]+(?:\.[A-Za-z]+)*$")
_MULTI_DOT_ALPHA_ABBREV_RE = re.compile(r"^[A-Za-z]+(?:\.[A-Za-z]+)+$")
_INTERNAL_ABBREV_CONT_RE = re.compile(r"^[A-Za-z]+\.")
_ROMAN_NUMERAL_WITH_I_RE = re.compile(r"^[IVXLCDM]+$")
_ROMAN_NUMERAL_NO_SINGLE_I_RE = re.compile(r"^(?:[VXLCDM][IVXLCDM]*|I[IVXLCDM]+)$")
_STRAIGHT_QUOTE_RE = re.compile(r'"([^"]+)"')
_CURLY_QUOTE_RE = re.compile(r"\u201c([^\u201c\u201d]+)\u201d")


def _is_ascii_digit(ch: str) -> bool:
    return len(ch) == 1 and "0" <= ch <= "9"


def _has_alnum(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _extract_next_word(rest: str) -> str:
    n = len(rest)
    i = 0
    if not rest or not rest[0].isalpha():
        return ""
    while i < n and rest[i].isalpha():
        i += 1
    while i + 1 < n and rest[i] == "." and rest[i + 1].isalpha():
        i += 1
        while i < n and rest[i].isalpha():
            i += 1
    return rest[:i]


def _extract_word_before_dot(text: str, dot_idx: int) -> tuple[str, int]:
    """Return the dotted/alphanumeric token ending right before dot_idx and its start index."""
    j = dot_idx - 1
    while j >= 0 and (text[j].isalnum() or text[j] == "."):
        j -= 1
    start = j + 1
    token = text[start:dot_idx].strip(".")
    return token, start


def _previous_word_before(text: str, pos: int) -> str:
    """Return the immediately preceding word before index pos, stripped of whitespace."""
    j = pos - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    end = j + 1
    while j >= 0 and (text[j].isalnum() or text[j] == "."):
        j -= 1
    return text[j + 1 : end]


def split_academic_sentences(text: str) -> list[str]:
    """Split academic philosophical prose into sentences using exact scholarly boundary rules.

    Reuses the exact abbreviation, initial, decimal/section-number, parenthetical,
    and embedded-quote boundary rules of `count_academic_sentences`.
    """
    if not text or not text.strip():
        return []

    src = text.strip()
    n = len(src)
    sentences: list[str] = []
    seg_start = 0
    paren_depth = 0
    i = 0

    while i < n:
        ch = src[i]

        if ch in ("(", "["):
            paren_depth += 1
            i += 1
            continue
        if ch in (")", "]"):
            if paren_depth > 0:
                paren_depth -= 1
            i += 1
            continue

        if ch in (".", "?", "!", "\u2026"):
            # Collapse ellipsis runs ("..." or "\u2026") to their final character.
            is_ellipsis = ch == "\u2026"
            dot_start = i
            if ch == ".":
                k = i
                dot_count = 0
                while k < n and (
                    src[k] == "."
                    or (src[k] == " " and k + 1 < n and src[k + 1] == "." and dot_count >= 1)
                ):
                    if src[k] == ".":
                        dot_count += 1
                    k += 1
                if dot_count >= 3:
                    is_ellipsis = True
                    last_dot = dot_start
                    for pos in range(dot_start, k):
                        if src[pos] == ".":
                            last_dot = pos
                    i = last_dot

            # Decimal or section number like 3.14 or 2.1: never a sentence boundary.
            if ch == "." and not is_ellipsis and i + 1 < n and _is_ascii_digit(src[i + 1]):
                i += 1
                continue

            # Consume any trailing closing quotes / brackets / parens attached to this punctuation,
            # updating paren_depth along the way unless this whole segment opened with '(' at seg_start.
            end_idx = i + 1
            temp_depth = paren_depth
            while end_idx < n and src[end_idx] in CLOSING_TRAILERS:
                if src[end_idx] in (")", "]") and temp_depth > 0:
                    temp_depth -= 1
                end_idx += 1

            has_closing_trailer = end_idx > i + 1

            # Check whether we are still trapped inside an unclosed parenthetical citation/aside
            # that started mid-sentence (as opposed to a standalone parenthetical sentence "(This matters.)").
            seg_prefix = src[seg_start:dot_start].lstrip()
            standalone_paren_sentence = bool(seg_prefix) and seg_prefix[0] in ("(", "[")
            if temp_depth > 0 and not standalone_paren_sentence:
                paren_depth = temp_depth
                i = end_idx
                continue

            # Look ahead past whitespace to inspect the next character / word.
            look = end_idx
            while look < n and src[look].isspace():
                look += 1

            # Check abbreviation / initial suppression for single periods.
            if ch == "." and not is_ellipsis and look < n:
                token, token_start = _extract_word_before_dot(src, dot_start)
                token_lower = token.lower()
                next_ch = src[look]
                rest = src[look:]
                next_word_direct = _extract_next_word(rest)
                is_mid_cont = (
                    _is_ascii_digit(next_ch)
                    or next_ch.islower()
                    or next_ch in MID_SENTENCE_CONTINUATION_CHARS
                )

                # 0. Internal period inside a multi-dot alphabetic abbreviation/initialism
                # with no following whitespace ("Ph.D.", "D.Phil.", "U.S.A.", "e.g.").
                if (
                    not has_closing_trailer
                    and look == end_idx
                    and bool(_ALPHA_DOTTED_TOKEN_RE.fullmatch(token))
                    and bool(_INTERNAL_ABBREV_CONT_RE.match(rest))
                ):
                    paren_depth = temp_depth
                    i = end_idx
                    continue

                # 1. Unambiguous non-word cues & titles ("e.g.", "i.e.", "cf.", "Dr.", "Prof.").
                if not has_closing_trailer and token_lower in STRICT_NONTERMINAL_ABBREVS:
                    paren_depth = temp_depth
                    i = end_idx
                    continue

                # 2. Exact-case titles ("St. Thomas", "Mt. Olympus", "Ms. Anscombe").
                if (
                    not has_closing_trailer
                    and token in CAPITALIZED_TITLE_ABBREVS
                    and next_word_direct
                    and next_word_direct[0].isupper()
                    and next_word_direct not in SENTENCE_STARTER_WORDS
                ):
                    paren_depth = temp_depth
                    i = end_idx
                    continue

                # 3. Single-letter lowercase scholarly abbreviations ("p. 86", "n. 4", "c. 1700", "Clarke v. Leibniz").
                if not has_closing_trailer and token in LOWERCASE_SINGLE_LETTER_ABBREVS:
                    if _is_ascii_digit(next_ch) or next_ch.islower() or next_ch in ("(", "["):
                        paren_depth = temp_depth
                        i = end_idx
                        continue
                    if token == "v":
                        prev_v = _previous_word_before(
                            src[seg_start:n], token_start - seg_start
                        ).strip(".")
                        if (
                            prev_v
                            and prev_v[0].isupper()
                            and next_word_direct
                            and next_word_direct[0].isupper()
                            and next_word_direct not in SENTENCE_STARTER_WORDS
                        ):
                            paren_depth = temp_depth
                            i = end_idx
                            continue

                # 4. Non-word bibliographic locators ("pp. 21-23", "Vol. II", "Bk. I", "Ch. 3", "eq. (4)").
                if not has_closing_trailer and token_lower in NONWORD_LOCATOR_ABBREVS:
                    if (
                        is_mid_cont
                        or bool(_ROMAN_NUMERAL_WITH_I_RE.fullmatch(next_word_direct))
                        or (
                            len(next_word_direct) == 1
                            and next_word_direct.isupper()
                            and next_word_direct != "A"
                        )
                    ):
                        paren_depth = temp_depth
                        i = end_idx
                        continue

                # 5. Ambiguous real-word abbreviations ("no. 4", "Art. IV", "par. 12", "app. B", "ms. 14", "sec. 2").
                if not has_closing_trailer and token_lower in AMBIGUOUS_WORD_ABBREVS:
                    if is_mid_cont or bool(
                        _ROMAN_NUMERAL_NO_SINGLE_I_RE.fullmatch(next_word_direct)
                    ):
                        paren_depth = temp_depth
                        i = end_idx
                        continue
                    if token_lower in ("app", "fig", "pt", "sec"):
                        if (
                            len(next_word_direct) == 1
                            and next_word_direct.isupper()
                            and next_word_direct not in ("A", "I")
                        ):
                            paren_depth = temp_depth
                            i = end_idx
                            continue
                        if token and token[0].isupper() and next_word_direct == "A":
                            after_a = rest[1:].lstrip()
                            if (
                                not after_a
                                or after_a[0].islower()
                                or after_a[0] in (".", "?", "!", ",", ";", ":", ")", "]", '"', "'", "\u201d", "\u2019")
                            ):
                                paren_depth = temp_depth
                                i = end_idx
                                continue

                # 6. Editorial/bibliographic abbreviations ("ed. J. Earman", "2nd rev. ed., p. 5", "trans. Kemp Smith").
                if not has_closing_trailer and token_lower in EDITORIAL_ABBREVS:
                    if is_mid_cont or (
                        next_word_direct
                        and next_word_direct[0].isupper()
                        and next_word_direct not in SENTENCE_STARTER_WORDS
                    ):
                        paren_depth = temp_depth
                        i = end_idx
                        continue

                # 7. Contextual abbreviations ("Earman et al. (1987)", "ibid. (p. 52)", "etc. (see sec. 2)").
                if token_lower in CONTEXTUAL_ABBREVS:
                    if is_mid_cont:
                        paren_depth = temp_depth
                        i = end_idx
                        continue

                # 8. Dotted initialism or multi-part alphabetic abbreviation without spaces
                # like "U.S.", "U.S.A.", "Ph.D.", "D.Phil.", or "e.g."
                if not has_closing_trailer and bool(_MULTI_DOT_ALPHA_ABBREV_RE.fullmatch(token)):
                    next_word = _extract_next_word(rest.lstrip("(\"'[\u201c\u2018"))
                    if next_word not in SENTENCE_STARTER_WORDS:
                        paren_depth = temp_depth
                        i = end_idx
                        continue

                # 9. Single uppercase initial like "W." in "W. V. O. Quine" or "T. Maudlin".
                if not has_closing_trailer and len(token) == 1 and token.isupper():
                    # Chained initial: followed immediately by another "[A-Z]."
                    if len(rest) >= 2 and rest[0].isupper() and rest[1] == ".":
                        paren_depth = temp_depth
                        i = end_idx
                        continue

                    prev_word = _previous_word_before(src[seg_start:n], token_start - seg_start)
                    prev_clean = prev_word.strip(".")

                    # First token in the sentence ("T. Maudlin argues..."): an initial alone isn't a sentence.
                    if not _has_alnum(src[seg_start:token_start]):
                        paren_depth = temp_depth
                        i = end_idx
                        continue

                    # Preceded by another initial ("W. V. O. Quine") or citation cue ("by T. Maudlin"):
                    is_after_initial = (
                        prev_word.endswith(".")
                        and len(prev_clean) >= 1
                        and prev_clean.split(".")[-1].isupper()
                        and len(prev_clean.split(".")[-1]) == 1
                    )
                    if (is_after_initial or prev_clean.lower() in INITIAL_PRECEDING_CUES) and (
                        next_word_direct not in SENTENCE_STARTER_WORDS
                    ):
                        paren_depth = temp_depth
                        i = end_idx
                        continue

            # Embedded quoted question/exclamation or ellipsis followed by lowercase continuation:
            # e.g. '"Is spacetime substantival?" asks Earman.' or 'spacetime is ... relational'
            if look < n:
                next_visible = src[look]
                if next_visible.islower() or next_visible in (",", ";", ":"):
                    paren_depth = temp_depth
                    i = end_idx
                    continue

            # Ensure the segment being closed actually contains alphanumeric text.
            segment = src[seg_start:end_idx].strip()
            if segment and _has_alnum(segment):
                sentences.append(segment)
            paren_depth = temp_depth
            seg_start = look
            i = look
            continue

        i += 1

    # Capture any trailing unpunctuated sentence currently being written.
    if seg_start < n:
        trailing = src[seg_start:].strip()
        if trailing and _has_alnum(trailing):
            sentences.append(trailing)

    return sentences


def count_academic_sentences(text: str) -> int:
    """Count sentences in academic philosophical prose accurately.

    Handles scholarly abbreviations (e.g., i.e., cf., p., pp., sec., no., art., et al., ibid.),
    chained and single author initials (W. V. O. Quine, T. Maudlin), decimals/section
    numbers (2.1, 3.14), parenthetical citations (including after et al. / ibid. / etc.),
    embedded quoted questions/exclamations followed by lowercase attribution
    ("Is spacetime substantival?" asks Earman.), and trailing unpunctuated clauses.
    """
    return len(split_academic_sentences(text))


def extract_direct_quotes(text: str, min_length: int = 20) -> list[str]:
    """Extract unique double-quoted strings (straight or curly) with length >= min_length."""
    if not text:
        return []

    matches: list[tuple[int, str]] = []
    for m in _STRAIGHT_QUOTE_RE.finditer(text):
        matches.append((m.start(), m.group(1)))
    for m in _CURLY_QUOTE_RE.finditer(text):
        matches.append((m.start(), m.group(1)))

    matches.sort(key=lambda item: item[0])
    seen: set[str] = set()
    quotes: list[str] = []
    for _, raw in matches:
        normalized = " ".join(raw.split()).strip()
        if len(normalized) >= min_length and normalized not in seen:
            seen.add(normalized)
            quotes.append(normalized)
    return quotes


def compute_readings_digest(readings: Iterable[dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 hex digest over effective cascaded reading extracts."""
    entries: list[str] = []
    for r in readings:
        content_hash = hashlib.sha256(str(r.get("content_text") or "").encode("utf-8")).hexdigest()
        entry = json.dumps(
            [
                str(r.get("doc_id") or ""),
                str(r.get("kind") or ""),
                str(r.get("locator") or ""),
                content_hash,
            ],
            separators=(",", ":"),
            ensure_ascii=True,
        )
        entries.append(entry)
    entries.sort()
    payload = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_part_grade_hash(
    draft_text: str,
    job: str,
    readings: Iterable[dict[str, Any]],
) -> str:
    """Compute SHA-256 over normalized draft_text, Part job, and cascaded reading digest."""
    normalized_draft = " ".join((draft_text or "").split())
    if not normalized_draft:
        return ""
    normalized_job = " ".join((job or "").split())
    readings_digest = compute_readings_digest(readings)
    payload = json.dumps(
        {
            "draft": normalized_draft,
            "job": normalized_job,
            "readings_digest": readings_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def compute_paragraph_rollup_hash(
    paragraph_job: str,
    parts: Iterable[dict[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 hex digest over a Paragraph's job and ordered Parts."""
    norm_para_job = " ".join((paragraph_job or "").split())
    part_entries: list[dict[str, Any]] = []
    for idx, pt in enumerate(parts):
        fb = pt.get("coach_feedback")
        fb_state = ""
        if isinstance(fb, dict):
            if isinstance(fb.get("job_state"), str) and fb["job_state"].strip():
                fb_state = fb["job_state"].strip().lower()
            elif isinstance(fb.get("complete_for_job"), bool):
                has_draft = bool(str(pt.get("draft_text") or "").strip())
                fb_state = (
                    "satisfied"
                    if fb["complete_for_job"]
                    else ("partial" if has_draft else "not_started")
                )
        part_entries.append(
            {
                "pos": int(pt.get("position", idx)),
                "job": " ".join(str(pt.get("job") or "").split()),
                "draft": " ".join(str(pt.get("draft_text") or "").split()),
                "sentences": int(pt.get("sentence_count") or 0),
                "coach_state": fb_state,
            }
        )
    payload = json.dumps(
        {
            "paragraph_job": norm_para_job,
            "parts": part_entries,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
