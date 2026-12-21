"""Unit tests for academic prose sentence counting, direct-quote extraction, and hashing."""

from __future__ import annotations

import json
import re
import unittest

from gloss import text_metrics
from gloss.db import compute_paragraph_job_rollup
from gloss.server import STATIC_DIR
from gloss.text_metrics import (
    compute_paragraph_rollup_hash,
    compute_part_grade_hash,
    compute_readings_digest,
    count_academic_sentences,
    extract_direct_quotes,
    split_academic_sentences,
)


class TextMetricsTests(unittest.TestCase):
    def test_empty_and_whitespace_return_zero(self) -> None:
        self.assertEqual(count_academic_sentences(""), 0)
        self.assertEqual(count_academic_sentences("   \n\t  "), 0)

    def test_scholarly_abbreviations_and_citations_do_not_split_falsely(self) -> None:
        prose = (
            "W. V. O. Quine (1948, pp. 21-23) argues that ontological commitment tracks "
            "bound variables, e.g. in physical theory (cf. Earman et al. 1989, sec. 2.1, p. 175)."
        )
        self.assertEqual(count_academic_sentences(prose), 1)

    def test_multiple_sentences_with_initials_and_abbreviations(self) -> None:
        prose = (
            "T. Maudlin (1988, p. 86) rejects manifold substantivalism, i.e. bare point haecceitism. "
            "Following D. H. Mellor and J. M. E. McTaggart, cf. ch. 3, he treats geometric relations "
            "as essential (ibid., pp. 88-90). "
            "Consider point P. It cannot exist without metric tensor g."
        )
        self.assertEqual(count_academic_sentences(prose), 4)

    def test_embedded_quoted_question_and_trailing_unpunctuated_clause(self) -> None:
        prose = (
            '"Is spacetime a bare manifold?" asks Earman (1989, p. 175). '
            "Substantivalists who deny Leibniz Equivalence face indeterminism. "
            "Yet metric essentialism incurs a steep modal price"
        )
        self.assertEqual(count_academic_sentences(prose), 3)

    def test_decimals_and_section_numbers_stay_intact(self) -> None:
        prose = "In sec. 2.1.4, curvature shifts by 0.05 radians across region H."
        self.assertEqual(count_academic_sentences(prose), 1)

    def test_dotted_numbers_at_sentence_boundaries_do_not_falsely_merge(self) -> None:
        self.assertEqual(
            count_academic_sentences("See sec. 2.1. Substantivalism fails."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("We prove this in 2.1. Maudlin rejects it."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("Curvature shifts by 0.05. Einstein noticed this immediately."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("See sec. 2.1.4. Earman replies in ch. 3."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("(See sec. 2.1.) Maudlin rejects it."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("We proved this (see sec. 2.1.). Maudlin rejects it."),
            2,
        )

    def test_multi_dot_abbreviations_and_quoted_initialisms(self) -> None:
        self.assertEqual(
            count_academic_sentences("Earman got his Ph.D. from Princeton."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("She earned a D.Phil. at Oxford."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("See U.S.A. today."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("See U.S.A. Supreme Court rulings."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("J.L.A. Garcia defends virtue ethics."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("She earned a D.Phil. However, she pursued physics."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("He left the U.S.A. It changed his philosophical outlook."),
            2,
        )
        self.assertEqual(
            count_academic_sentences('He moved to the "U.S." Maudlin disagrees.'),
            2,
        )
        self.assertEqual(
            count_academic_sentences('He moved to the "U.S.A." Maudlin disagrees.'),
            2,
        )
        self.assertEqual(
            count_academic_sentences('He earned a "Ph.D." Maudlin earned one too.'),
            2,
        )
        self.assertEqual(
            count_academic_sentences('He praised the "U.S." constitution.'),
            1,
        )

    def test_contextual_abbreviations_before_parentheticals_and_brackets(self) -> None:
        self.assertEqual(
            count_academic_sentences("Earman et al. (1987) argue that spacetime is not bare."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("See ibid. (p. 52) for details."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("Points, regions, etc. (see sec. 2) are excluded."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("Points, regions, etc. [see sec. 2] are excluded."),
            1,
        )
        self.assertEqual(
            count_academic_sentences("We follow Earman et al. However, Maudlin disagrees."),
            2,
        )

    def test_ambiguous_english_word_abbreviations_do_not_falsely_merge_sentences(self) -> None:
        self.assertEqual(
            count_academic_sentences("The answer is no. Therefore we reject substantivalism."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("The answer is no. Maudlin rejects substantivalism."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("The answer is no. I reject substantivalism."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("Can bare points persist? No. Metric relations individuate them."),
            3,
        )
        self.assertEqual(
            count_academic_sentences('He says "No." Then he leaves.'),
            2,
        )
        self.assertEqual(
            count_academic_sentences(
                "Consider the debate between relationism and substantivalism in art. We turn next to physics."
            ),
            2,
        )
        self.assertEqual(
            count_academic_sentences("The pulse lasted 15 ms. Metric detectors recorded it."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("Consult the Oxford ms. It omits the corollary."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("Their arguments remain on a par. Next we compare modal costs."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("He built an app. A user tested it."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("Suppose M contains a point p. It bears metric g essentially."),
            2,
        )
        self.assertEqual(
            count_academic_sentences("This appeared on May 1st. Next came Clarke's reply."),
            2,
        )
        self.assertEqual(
            count_academic_sentences(
                "See Kant's First Critique, Kemp Smith trans. However, Guyer and Wood disagree."
            ),
            2,
        )

    def test_ambiguous_abbreviations_still_suppress_genuine_citations_and_titles(self) -> None:
        self.assertEqual(
            count_academic_sentences("See Journal of Philosophy, Vol. 84, No. 10, pp. 515-525."),
            1,
        )
        self.assertEqual(
            count_academic_sentences(
                "Under Art. IV, sec. 2, par. 3, and app. B, compare fig. 1 and ms. 14."
            ),
            1,
        )
        self.assertEqual(
            count_academic_sentences(
                "See App. A for the derivation and Bk. I, Ch. II of Principia."
            ),
            1,
        )
        self.assertEqual(
            count_academic_sentences(
                "Ms. Anscombe (1957, p. 12) and St. Augustine analyze intention, cf. Clarke v. Leibniz."
            ),
            1,
        )
        self.assertEqual(
            count_academic_sentences(
                "See Kant's Critique, trans. N. Kemp Smith, 2nd rev. ed., p. 45."
            ),
            1,
        )

    def test_backend_and_frontend_sentence_counter_sets_are_in_exact_parity(self) -> None:
        js_src = (STATIC_DIR / "js" / "sentences.js").read_text(encoding="utf-8")
        shared_set_names = (
            "LOWERCASE_SINGLE_LETTER_ABBREVS",
            "STRICT_NONTERMINAL_ABBREVS",
            "CAPITALIZED_TITLE_ABBREVS",
            "NONWORD_LOCATOR_ABBREVS",
            "AMBIGUOUS_WORD_ABBREVS",
            "EDITORIAL_ABBREVS",
            "CONTEXTUAL_ABBREVS",
            "INITIAL_PRECEDING_CUES",
            "SENTENCE_STARTER_WORDS",
            "MID_SENTENCE_CONTINUATION_CHARS",
            "CLOSING_TRAILERS",
        )
        for name in shared_set_names:
            py_set = getattr(text_metrics, name)
            m = re.search(rf"const\s+{name}\s*=\s*new\s+Set\(\[([\s\S]*?)\]\);", js_src)
            self.assertIsNotNone(m, f"Missing Set {name} in sentences.js")
            assert m is not None
            raw_array = "[" + re.sub(r",\s*\]", "]", m.group(1).strip() + "]")
            # Normalize single-quoted JS string literals (e.g. '"') to valid JSON strings
            raw_array = raw_array.replace("""'"'""", '"\\""')
            js_items = set(json.loads(raw_array))
            self.assertEqual(js_items, set(py_set), f"Parity mismatch for {name}")

        # Verify multi-dot alphabetic abbreviation regexes and guards mirror text_metrics.py
        self.assertIn(
            f"const ALPHA_DOTTED_TOKEN_RE = /{text_metrics._ALPHA_DOTTED_TOKEN_RE.pattern}/;",
            js_src,
        )
        self.assertIn(
            f"const MULTI_DOT_ALPHA_ABBREV_RE = /{text_metrics._MULTI_DOT_ALPHA_ABBREV_RE.pattern}/;",
            js_src,
        )
        self.assertIn(
            f"const INTERNAL_ABBREV_CONT_RE = /{text_metrics._INTERNAL_ABBREV_CONT_RE.pattern}/;",
            js_src,
        )
        self.assertIn("!hasClosingTrailer && MULTI_DOT_ALPHA_ABBREV_RE.test(token)", js_src)
        self.assertIn("look === endIdx", js_src)

    def test_extract_direct_quotes_straight_and_curly_min_length(self) -> None:
        draft = (
            'Earman rejects "hole" talk, writing that '
            '"Diffeomorphic models represent the same physical situation" '
            "and later adding \u201cDeterminism should fail only for a reason of empirical physics\u201d "
            'rather than "mere dogma".'
        )
        quotes = extract_direct_quotes(draft, min_length=20)
        self.assertEqual(
            quotes,
            [
                "Diffeomorphic models represent the same physical situation",
                "Determinism should fail only for a reason of empirical physics",
            ],
        )

    def test_grade_hash_determinism_and_sensitivity(self) -> None:
        r1 = {"doc_id": "earman-1989", "kind": "pages", "locator": "p. 175", "content_text": "Alpha"}
        r2 = {"doc_id": "maudlin-1988", "kind": "concordance", "locator": "metric", "content_text": "Beta"}

        # Order of readings should not perturb the digest
        self.assertEqual(compute_readings_digest([r1, r2]), compute_readings_digest([r2, r1]))

        h_base = compute_part_grade_hash("Sentence one.", "Define substantivalism.", [r1, r2])
        self.assertTrue(len(h_base) == 64)

        # Empty draft produces empty hash
        self.assertEqual(compute_part_grade_hash("   ", "Define substantivalism.", [r1]), "")

        # Mutating draft, job, or reading content changes the hash
        h_draft = compute_part_grade_hash("Sentence one revised.", "Define substantivalism.", [r1, r2])
        h_job = compute_part_grade_hash("Sentence one.", "Refute substantivalism.", [r1, r2])
        r2_refreshed = {**r2, "content_text": "Beta updated"}
        h_reading = compute_part_grade_hash("Sentence one.", "Define substantivalism.", [r1, r2_refreshed])

        self.assertNotEqual(h_base, h_draft)
        self.assertNotEqual(h_base, h_job)
        self.assertNotEqual(h_base, h_reading)

    def test_split_academic_sentences_preserves_scholarly_boundaries_and_count_parity(self) -> None:
        self.assertEqual(split_academic_sentences(""), [])
        self.assertEqual(split_academic_sentences("   \n\t "), [])

        single = (
            "W. V. O. Quine (1948, pp. 21-23) argues that ontological commitment tracks "
            "bound variables, e.g. in physical theory (cf. Earman et al. 1989, sec. 2.1, p. 175)."
        )
        self.assertEqual(split_academic_sentences(single), [single])

        multi = (
            "T. Maudlin (1988, p. 86) rejects manifold substantivalism, i.e. bare point haecceitism. "
            "Following D. H. Mellor and J. M. E. McTaggart, cf. ch. 3, he treats geometric relations "
            "as essential (ibid., pp. 88-90). "
            "Consider point P. It cannot exist without metric tensor g."
        )
        parts = split_academic_sentences(multi)
        self.assertEqual(
            parts,
            [
                "T. Maudlin (1988, p. 86) rejects manifold substantivalism, i.e. bare point haecceitism.",
                "Following D. H. Mellor and J. M. E. McTaggart, cf. ch. 3, he treats geometric relations as essential (ibid., pp. 88-90).",
                "Consider point P.",
                "It cannot exist without metric tensor g.",
            ],
        )

        quoted_and_trailing = (
            '"Is spacetime a bare manifold?" asks Earman (1989, p. 175). '
            "The answer is no. "
            "Yet metric essentialism incurs a steep modal price"
        )
        self.assertEqual(
            split_academic_sentences(quoted_and_trailing),
            [
                '"Is spacetime a bare manifold?" asks Earman (1989, p. 175).',
                "The answer is no.",
                "Yet metric essentialism incurs a steep modal price",
            ],
        )

        # Invariant across diverse scholarly inputs
        for sample in (
            single,
            multi,
            quoted_and_trailing,
            "See sec. 2.1. Substantivalism fails.",
            "Earman et al. (1987) argue against bare points. However, Maudlin disagrees.",
            'He moved to the "U.S.A." Maudlin disagrees.',
        ):
            self.assertEqual(
                len(split_academic_sentences(sample)),
                count_academic_sentences(sample),
            )

    def test_paragraph_rollup_hash_matches_legacy_complete_for_job_semantics(self) -> None:
        # Legacy {complete_for_job: False} on empty/whitespace draft_text MUST hash identically
        # to modern {job_state: "not_started"}, matching compute_paragraph_job_rollup().
        for empty_draft in ("", "   \n\t "):
            legacy_empty = [
                {
                    "id": 1,
                    "position": 0,
                    "job": "State the hole diffeomorphism.",
                    "draft_text": empty_draft,
                    "sentence_count": 0,
                    "coach_feedback": {"complete_for_job": False},
                }
            ]
            modern_empty = [
                {
                    "id": 1,
                    "position": 0,
                    "job": "State the hole diffeomorphism.",
                    "draft_text": empty_draft,
                    "sentence_count": 0,
                    "coach_feedback": {"job_state": "not_started"},
                }
            ]
            blank_state_empty = [
                {
                    "id": 1,
                    "position": 0,
                    "job": "State the hole diffeomorphism.",
                    "draft_text": empty_draft,
                    "sentence_count": 0,
                    "coach_feedback": {"job_state": "  ", "complete_for_job": False},
                }
            ]
            self.assertEqual(
                compute_paragraph_job_rollup(legacy_empty)["not_started_parts"],
                1,
            )
            self.assertEqual(
                compute_paragraph_job_rollup(legacy_empty)["partial_parts"],
                0,
            )
            h_legacy = compute_paragraph_rollup_hash("Define the hole argument.", legacy_empty)
            h_modern = compute_paragraph_rollup_hash("Define the hole argument.", modern_empty)
            h_blank = compute_paragraph_rollup_hash("Define the hole argument.", blank_state_empty)
            self.assertEqual(h_legacy, h_modern)
            self.assertEqual(h_blank, h_modern)

        # On non-empty draft_text, legacy {complete_for_job: False} maps to 'partial',
        # and {complete_for_job: True} maps to 'satisfied'.
        legacy_partial = [
            {
                "id": 1,
                "position": 0,
                "job": "State the hole diffeomorphism.",
                "draft_text": "Consider active diffeomorphism d.",
                "sentence_count": 1,
                "coach_feedback": {"complete_for_job": False},
            }
        ]
        modern_partial = [
            {**legacy_partial[0], "coach_feedback": {"job_state": "partial"}}
        ]
        self.assertEqual(
            compute_paragraph_job_rollup(legacy_partial)["partial_parts"],
            1,
        )
        self.assertEqual(
            compute_paragraph_rollup_hash("Define the hole argument.", legacy_partial),
            compute_paragraph_rollup_hash("Define the hole argument.", modern_partial),
        )

        legacy_sat = [
            {**legacy_partial[0], "coach_feedback": {"complete_for_job": True}}
        ]
        modern_sat = [
            {**legacy_partial[0], "coach_feedback": {"job_state": "satisfied"}}
        ]
        self.assertEqual(
            compute_paragraph_job_rollup(legacy_sat)["satisfied_parts"],
            1,
        )
        self.assertEqual(
            compute_paragraph_rollup_hash("Define the hole argument.", legacy_sat),
            compute_paragraph_rollup_hash("Define the hole argument.", modern_sat),
        )
        self.assertNotEqual(
            compute_paragraph_rollup_hash("Define the hole argument.", legacy_partial),
            compute_paragraph_rollup_hash("Define the hole argument.", legacy_sat),
        )


if __name__ == "__main__":
    unittest.main()
