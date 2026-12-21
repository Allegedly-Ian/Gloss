"""Unit tests for academic prose sentence counting, direct-quote extraction, and hashing."""

from __future__ import annotations

import unittest

from gloss.text_metrics import (
    compute_part_grade_hash,
    compute_readings_digest,
    count_academic_sentences,
    extract_direct_quotes,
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


if __name__ == "__main__":
    unittest.main()
