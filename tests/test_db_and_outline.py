"""Tests for SQLite schema, 0600 file permissions, hierarchy CRUD/reordering, readings cascade, and outline I/O."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import Database, NotFoundError, ValidationError
from gloss.export import render_paper_latex, render_paper_markdown
from gloss.outline_io import export_outline_json, parse_outline
from gloss.seed import ensure_seeded


class DatabaseAndOutlineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gloss-db-test-")
        self.data_dir, self.db_path, self.secrets_path = resolve_data_paths(data_dir=self._tmp.name)
        self.db = Database(self.db_path)
        self.config = ConfigStore(self.db, self.secrets_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_file_permissions_are_strict_0600_and_0700(self) -> None:
        dir_mode = stat.S_IMODE(self.data_dir.stat().st_mode)
        db_mode = stat.S_IMODE(self.db_path.stat().st_mode)
        secrets_mode = stat.S_IMODE(self.secrets_path.stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(db_mode, 0o600)
        self.assertEqual(secrets_mode, 0o600)

    def test_seed_sample_paper_populates_three_tier_hierarchy(self) -> None:
        seeded = ensure_seeded(self.db)
        self.assertIsNotNone(seeded)
        assert seeded is not None
        self.assertEqual(len(seeded["sections"]), 3)
        self.assertEqual(seeded["part_count"], 18)
        self.assertGreaterEqual(seeded["drafted_part_count"], 2)

        # Calling ensure_seeded again is idempotent when DB is non-empty
        self.assertIsNone(ensure_seeded(self.db))
        self.assertEqual(self.db.count_papers(), 1)

    def test_hierarchy_crud_and_contiguous_sibling_reordering(self) -> None:
        paper = self.db.create_paper(
            title="Substantivalism and Modality",
            thesis="Spacetime points are structural roles.",
            author="E. Noether",
            init_structure=False,
        )
        pid = paper["id"]

        s1 = self.db.create_section(pid, "1. Setup", job="Setup job", init_children=False)
        s2 = self.db.create_section(pid, "2. Objection", job="Objection job", init_children=False)
        s3 = self.db.create_section(pid, "1.5 Bridge", job="Bridge job", position=1, init_children=False)

        tree = self.db.get_paper_tree(pid)
        self.assertEqual([s["id"] for s in tree["sections"]], [s1["id"], s3["id"], s2["id"]])
        self.assertEqual([s["position"] for s in tree["sections"]], [0, 1, 2])

        # Move s2 up -> [s1, s2, s3]
        self.db.move_section(s2["id"], direction="up")
        tree = self.db.get_paper_tree(pid)
        self.assertEqual([s["id"] for s in tree["sections"]], [s1["id"], s2["id"], s3["id"]])
        self.assertEqual([s["position"] for s in tree["sections"]], [0, 1, 2])

        # Create paragraphs & parts, reorder, delete, and verify contiguous 0..N-1 positions
        p1 = self.db.create_paragraph(s1["id"], job="Para 1", init_children=False)
        p2 = self.db.create_paragraph(s1["id"], job="Para 2", init_children=False)
        self.db.move_paragraph(p2["id"], position=0)
        tree = self.db.get_paper_tree(pid)
        self.assertEqual(
            [p["id"] for p in tree["sections"][0]["paragraphs"]],
            [p2["id"], p1["id"]],
        )

        pt_a = self.db.create_part(p1["id"], job="Part A", draft_text="First sentence. Second sentence.")
        pt_b = self.db.create_part(p1["id"], job="Part B", draft_text="Third sentence.")
        pt_c = self.db.create_part(p1["id"], job="Part C", position=1)
        self.assertEqual(pt_a["sentence_count"], 2)

        tree = self.db.get_paper_tree(pid)
        para1_tree = tree["sections"][0]["paragraphs"][1]
        self.assertEqual([pt["id"] for pt in para1_tree["parts"]], [pt_a["id"], pt_c["id"], pt_b["id"]])
        self.assertEqual([pt["position"] for pt in para1_tree["parts"]], [0, 1, 2])

        self.db.delete_part(pt_c["id"])
        tree = self.db.get_paper_tree(pid)
        para1_tree = tree["sections"][0]["paragraphs"][1]
        self.assertEqual([pt["id"] for pt in para1_tree["parts"]], [pt_a["id"], pt_b["id"]])
        self.assertEqual([pt["position"] for pt in para1_tree["parts"]], [0, 1])

    def test_cascaded_readings_and_scope_integrity_and_cleanup(self) -> None:
        p1 = self.db.create_paper("Paper One", init_structure=True)
        p2 = self.db.create_paper("Paper Two", init_structure=True)

        sec1 = p1["sections"][0]
        para1 = sec1["paragraphs"][0]
        part1 = para1["parts"][0]
        other_sec = p2["sections"][0]

        # Cross-paper scope attachment must be rejected
        with self.assertRaises(ValidationError):
            self.db.create_reading(
                paper_id=p1["id"],
                scope_type="section",
                scope_id=other_sec["id"],
                doc_id="earman-1989",
                doc_title="Earman 1989",
                kind="pages",
                locator="p. 10",
                content_text="Text",
            )

        r_paper = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="paper",
            scope_id=p1["id"],
            doc_id="doc-paper",
            doc_title="Paper Wide",
            kind="pages",
            locator="p. 1",
            content_text="Paper extract",
        )
        r_sec = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="section",
            scope_id=sec1["id"],
            doc_id="doc-sec",
            doc_title="Section Wide",
            kind="concordance",
            locator="hole",
            content_text="Section extract",
        )
        r_para = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="paragraph",
            scope_id=para1["id"],
            doc_id="doc-para",
            doc_title="Para Wide",
            kind="search",
            locator="metric",
            content_text="Paragraph extract",
        )
        r_part = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="part",
            scope_id=part1["id"],
            doc_id="doc-part",
            doc_title="Part Specific",
            kind="pages",
            locator="p. 99",
            content_text="Part extract",
        )

        cascaded = self.db.list_readings(p1["id"], part_id=part1["id"])
        self.assertEqual(
            [r["id"] for r in cascaded],
            [r_paper["id"], r_sec["id"], r_para["id"], r_part["id"]],
        )

        # Deleting the section cleans up readings scoped to section, its paragraphs, and its parts
        self.db.delete_section(sec1["id"])
        remaining = self.db.list_readings(p1["id"])
        self.assertEqual([r["id"] for r in remaining], [r_paper["id"]])
        with self.assertRaises(NotFoundError):
            self.db.get_reading(r_part["id"])

    def test_delete_part_and_paragraph_reading_cleanup_and_update_reading_rebinding(self) -> None:
        p1 = self.db.create_paper("Paper Alpha", init_structure=False)
        p2 = self.db.create_paper("Paper Beta", init_structure=True)

        sec1 = self.db.create_section(p1["id"], "1. First", init_children=False)
        para1 = self.db.create_paragraph(sec1["id"], job="Para 1", init_children=False)
        pt1 = self.db.create_part(para1["id"], job="Part 1")
        pt2 = self.db.create_part(para1["id"], job="Part 2")
        para2 = self.db.create_paragraph(sec1["id"], job="Para 2", init_children=False)
        pt3 = self.db.create_part(para2["id"], job="Part 3")

        r_paper = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="paper",
            scope_id=p1["id"],
            doc_id="doc-root",
            doc_title="Root Reading",
            kind="pages",
            locator="p. 1",
            content_text="Root text",
        )
        r_para1 = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="paragraph",
            scope_id=para1["id"],
            doc_id="doc-para1",
            doc_title="Para 1 Reading",
            kind="concordance",
            locator="hole",
            content_text="Para 1 text",
        )
        r_pt1 = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="part",
            scope_id=pt1["id"],
            doc_id="doc-pt1",
            doc_title="Part 1 Reading",
            kind="pages",
            locator="p. 2",
            content_text="Part 1 text",
        )
        r_pt2 = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="part",
            scope_id=pt2["id"],
            doc_id="doc-pt2",
            doc_title="Part 2 Reading",
            kind="pages",
            locator="p. 3",
            content_text="Part 2 text",
        )
        r_rebind = self.db.create_reading(
            paper_id=p1["id"],
            scope_type="paper",
            scope_id=p1["id"],
            doc_id="doc-rebind",
            doc_title="Rebindable",
            kind="search",
            locator="metric",
            content_text="Search text",
        )

        # Re-bind r_rebind from whole-paper scope to pt3 scope within p1
        rebound = self.db.update_reading(
            r_rebind["id"],
            scope_type="part",
            scope_id=pt3["id"],
            doc_title="Rebound to Part 3",
            locator="p. 88",
        )
        self.assertEqual(rebound["scope_type"], "part")
        self.assertEqual(rebound["scope_id"], pt3["id"])
        self.assertEqual(rebound["doc_title"], "Rebound to Part 3")
        self.assertEqual(rebound["locator"], "p. 88")

        # Confirm r_rebind now cascades to pt3 but NOT to pt1
        pt1_ids = [r["id"] for r in self.db.list_readings(p1["id"], part_id=pt1["id"])]
        pt3_ids = [r["id"] for r in self.db.list_readings(p1["id"], part_id=pt3["id"])]
        self.assertIn(r_rebind["id"], pt3_ids)
        self.assertNotIn(r_rebind["id"], pt1_ids)

        # Cross-paper scope re-binding must be rejected across all scope levels
        other_sec = p2["sections"][0]
        other_para = other_sec["paragraphs"][0]
        other_part = other_para["parts"][0]
        for bad_scope, bad_id in (
            ("paper", p2["id"]),
            ("section", other_sec["id"]),
            ("paragraph", other_para["id"]),
            ("part", other_part["id"]),
        ):
            with self.assertRaises(ValidationError):
                self.db.update_reading(
                    r_rebind["id"],
                    scope_type=bad_scope,
                    scope_id=bad_id,
                )

        # delete_part cleans up readings scoped to pt1 while keeping pt2, para1, paper, and pt3 readings
        self.db.delete_part(pt1["id"])
        with self.assertRaises(NotFoundError):
            self.db.get_reading(r_pt1["id"])
        remaining_after_part = [r["id"] for r in self.db.list_readings(p1["id"])]
        self.assertCountEqual(
            remaining_after_part,
            [r_paper["id"], r_para1["id"], r_pt2["id"], r_rebind["id"]],
        )

        # delete_paragraph cleans up readings scoped to para1 AND its remaining child pt2
        self.db.delete_paragraph(para1["id"])
        for deleted_rid in (r_para1["id"], r_pt2["id"]):
            with self.assertRaises(NotFoundError):
                self.db.get_reading(deleted_rid)
        remaining_after_para = [r["id"] for r in self.db.list_readings(p1["id"])]
        self.assertCountEqual(remaining_after_para, [r_paper["id"], r_rebind["id"]])

    def test_markdown_and_json_outline_import_and_manuscript_exports(self) -> None:
        md_outline = """# Relativity, Eternalism, and Presentism
Author: H. Minkowski
Thesis: Special relativity's relativity of simultaneity refutes ontic presentism.

## 1. Simultaneity and Foliation Dependence
Job: Establish frame-relative simultaneity in Minkowski spacetime.

### Paragraph 1: Define standard Einstein synchrony and spacelike separation
- State Einstein's light-signal synchrony convention in inertial frames.
  Example: Two spatially separated clocks are Einstein-synchronous iff light takes equal coordinate time in each direction.
  Draft: Inertial observers synchronize distant clocks via Einstein's symmetric light-signal convention (cf. Einstein 1905, sec. 1). Events at spacelike separation reverse temporal order across boosted frames!
- Show that boosted observers disagree on which distant events are simultaneous with "here-now" & incur 100% symmetry ($c = 1$, #1_test ~ ^ \\ { }).
  Draft: For boosts along x, "simultaneity" becomes frame-relative & symmetric: 50% + 50% = 100% ($c = 1$, #1_test ~ ^ \\ { }) — see Putnam (1967, pp. 240--242).
"""
        parsed = parse_outline(md_outline, fmt="auto")
        paper = self.db.create_paper_from_tree(parsed)
        self.assertEqual(paper["title"], "Relativity, Eternalism, and Presentism")
        self.assertEqual(paper["author"], "H. Minkowski")
        self.assertEqual(len(paper["sections"]), 1)
        self.assertEqual(len(paper["sections"][0]["paragraphs"][0]["parts"]), 2)

        # Round-trip JSON outline export -> import
        exported_json = export_outline_json(paper)
        reparsed = parse_outline(exported_json, fmt="json")
        reimported = self.db.create_paper_from_tree(reparsed)
        self.assertEqual(reimported["title"], paper["title"])
        self.assertEqual(
            reimported["sections"][0]["paragraphs"][0]["parts"][0]["example_text"],
            "Two spatially separated clocks are Einstein-synchronous iff light takes equal coordinate time in each direction.",
        )

        # Markdown export assembles parts into unified paragraphs
        md_manuscript = render_paper_markdown(paper, include_placeholders=False)
        self.assertIn("# Relativity, Eternalism, and Presentism", md_manuscript)
        self.assertIn("## 1. Simultaneity and Foliation Dependence", md_manuscript)
        self.assertIn("Events at spacelike separation reverse temporal order across boosted frames! For boosts along x,", md_manuscript)

        # LaTeX export strips duplicate leading section number and escapes all 10 LaTeX specials
        tex_manuscript = render_paper_latex(paper, include_placeholders=False)
        self.assertIn(r"\documentclass[12pt]{article}", tex_manuscript)
        self.assertIn(r"\section{Simultaneity and Foliation Dependence}", tex_manuscript)
        self.assertNotIn(r"\section{1.", tex_manuscript)
        self.assertIn("``simultaneity''", tex_manuscript)
        self.assertIn(r"\&", tex_manuscript)
        self.assertIn(r"100\%", tex_manuscript)
        self.assertIn(r"\$c = 1\$", tex_manuscript)
        self.assertIn(r"\#1\_test", tex_manuscript)
        self.assertIn(r"\textasciitilde{}", tex_manuscript)
        self.assertIn(r"\textasciicircum{}", tex_manuscript)
        self.assertIn(r"\textbackslash{}", tex_manuscript)
        self.assertIn(r"\{ \}", tex_manuscript)
        self.assertIn("---", tex_manuscript)

    def test_markdown_outline_import_preserves_part_words_and_strips_explicit_part_prefixes(
        self,
    ) -> None:
        md_outline = """# Ontology of Spacetime Particulars
**Author:** T. Maudlin
**Thesis:** Metric essentialism individuates spacetime points structurally.

## 1. Substantival Particulars and Covariance
**Job:** Distinguish haecceitistic particulars from structural roles.

### Paragraph-level symmetry constraints
- Particulars in substantivalist ontologies retain primitive numerical identity.
- Partly because of general covariance, hole-dragged models remain solutions.
- Part of Maudlin's reply appeals to counterpart relations across worlds.
- Part 1 job.
- Part-whole relations in substantival spacetime resist mereological reduction.
- Part 1-based indexing of manifold neighborhoods.

### Paragraph 2: Explicit prefix delimiters
- Part 1: Define manifold substantivalism cleanly.
- Part 1.2 - Specify the smooth hole diffeomorphism.
- Part 1.3. Show general covariance of dragged fields.
- Part: State Leibniz Equivalence.
- Part \u2014 Derive underdetermination inside H.
- [Part] Clarify Earman and Norton's methodological moral.
- [Part 2]: Contrast fixed and dynamical metrics.

### Paragraph 3
**Job:** Bare H4 part heading with explicit Job metadata line.
#### Part 1
**Job:** State the focal modal thesis in 1-3 sentences.
"""
        parsed = parse_outline(md_outline, fmt="markdown")
        self.assertEqual(parsed["author"], "T. Maudlin")
        self.assertEqual(
            parsed["thesis"],
            "Metric essentialism individuates spacetime points structurally.",
        )
        sec = parsed["sections"][0]
        self.assertEqual(sec["job"], "Distinguish haecceitistic particulars from structural roles.")

        para1 = sec["paragraphs"][0]
        self.assertEqual(para1["job"], "Paragraph-level symmetry constraints")
        self.assertEqual(
            [pt["job"] for pt in para1["parts"]],
            [
                "Particulars in substantivalist ontologies retain primitive numerical identity.",
                "Partly because of general covariance, hole-dragged models remain solutions.",
                "Part of Maudlin's reply appeals to counterpart relations across worlds.",
                "Part 1 job.",
                "Part-whole relations in substantival spacetime resist mereological reduction.",
                "Part 1-based indexing of manifold neighborhoods.",
            ],
        )

        para2 = sec["paragraphs"][1]
        self.assertEqual(para2["job"], "Explicit prefix delimiters")
        self.assertEqual(
            [pt["job"] for pt in para2["parts"]],
            [
                "Define manifold substantivalism cleanly.",
                "Specify the smooth hole diffeomorphism.",
                "Show general covariance of dragged fields.",
                "State Leibniz Equivalence.",
                "Derive underdetermination inside H.",
                "Clarify Earman and Norton's methodological moral.",
                "Contrast fixed and dynamical metrics.",
            ],
        )

        para3 = sec["paragraphs"][2]
        self.assertEqual(para3["job"], "Bare H4 part heading with explicit Job metadata line.")
        self.assertEqual(len(para3["parts"]), 1)
        self.assertEqual(para3["parts"][0]["job"], "State the focal modal thesis in 1-3 sentences.")


if __name__ == "__main__":
    unittest.main()
