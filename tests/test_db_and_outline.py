"""Tests for SQLite schema, 0600 file permissions, hierarchy CRUD/reordering, readings cascade, and outline I/O."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import SCHEMA_VERSION, Database, NotFoundError, ValidationError, compute_paragraph_job_rollup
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

    def test_wave1_schema_upgrade_is_idempotent_lossless_and_preserves_0600_perms(self) -> None:
        """Build an exact Wave-1 SQLite DB (user_version=0, missing Wave-2 columns) and verify lossless migration."""
        wave1_sql = """
        CREATE TABLE settings (
            key TEXT PRIMARY KEY,
            value_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            thesis TEXT NOT NULL DEFAULT '',
            author TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            job TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE paragraphs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE parts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paragraph_id INTEGER NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '',
            example_text TEXT NOT NULL DEFAULT '',
            draft_text TEXT NOT NULL DEFAULT '',
            sentence_count INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL,
            accuracy_status TEXT NOT NULL DEFAULT 'ungraded'
                CHECK (accuracy_status IN ('ungraded', 'green', 'yellow', 'red')),
            accuracy_summary TEXT NOT NULL DEFAULT '',
            accuracy_rationale TEXT NOT NULL DEFAULT '',
            accuracy_citations TEXT NOT NULL DEFAULT '[]',
            quote_verifications TEXT NOT NULL DEFAULT '[]',
            accuracy_checked_at TEXT,
            last_graded_hash TEXT NOT NULL DEFAULT '',
            coach_feedback TEXT,
            coach_seq INTEGER NOT NULL DEFAULT 0,
            coach_checked_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            scope_type TEXT NOT NULL CHECK (scope_type IN ('paper', 'section', 'paragraph', 'part')),
            scope_id INTEGER NOT NULL,
            doc_id TEXT NOT NULL,
            doc_title TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL CHECK (kind IN ('pages', 'concordance', 'search')),
            locator TEXT NOT NULL DEFAULT '',
            query_params TEXT NOT NULL DEFAULT '{}',
            content_text TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL
        );
        CREATE TABLE evaluation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
            graded_hash TEXT NOT NULL,
            draft_snapshot TEXT NOT NULL,
            job_snapshot TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('green', 'yellow', 'red')),
            summary TEXT NOT NULL,
            rationale TEXT NOT NULL,
            citations_json TEXT NOT NULL DEFAULT '[]',
            quote_verifications_json TEXT NOT NULL DEFAULT '[]',
            trigger_source TEXT NOT NULL DEFAULT 'manual',
            created_at TEXT NOT NULL
        );
        """
        with tempfile.TemporaryDirectory(prefix="gloss-wave1-mig-") as tmpdir:
            legacy_db_path = Path(tmpdir) / "wave1.db"
            now = "2026-01-01T00:00:00.000+00:00"
            conn = sqlite3.connect(str(legacy_db_path))
            try:
                conn.executescript(wave1_sql)
                conn.execute("INSERT INTO settings VALUES ('example_slot', '\"frontier\"', ?)", (now,))
                conn.execute(
                    "INSERT INTO papers (id, title, thesis, author, created_at, updated_at) VALUES (1, 'Wave 1 Paper', 'Legacy thesis', 'J. Earman', ?, ?)",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO sections (id, paper_id, title, job, position, created_at, updated_at) VALUES (10, 1, '1. Legacy Section', 'Legacy sec job', 0, ?, ?)",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO paragraphs (id, section_id, job, position, created_at, updated_at) VALUES (20, 10, 'Legacy para job', 0, ?, ?)",
                    (now, now),
                )
                conn.execute(
                    """
                    INSERT INTO parts (
                        id, paragraph_id, job, example_text, draft_text, sentence_count, position,
                        accuracy_status, accuracy_summary, accuracy_rationale,
                        coach_feedback, coach_seq, created_at, updated_at
                    ) VALUES (
                        30, 20, 'Legacy part job', 'Legacy ex.', 'Legacy sentence.', 1, 0,
                        'green', 'Accurate legacy verdict', 'Detailed rationale',
                        ?, 3, ?, ?
                    )
                    """,
                    (
                        json.dumps(
                            {
                                "job_state": "satisfied",
                                "complete_for_job": True,
                                "fulfilled": ["Legacy point"],
                                "what_else_to_write": [],
                                "sentence_note": "1 of 3 sentences.",
                            }
                        ),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO readings (
                        id, paper_id, scope_type, scope_id, doc_id, doc_title, kind, locator, content_text, fetched_at
                    ) VALUES (40, 1, 'part', 30, 'earman-norton-1987', 'Earman & Norton', 'pages', 'p. 518', 'Legacy extract', ?)
                    """,
                    (now,),
                )
                conn.execute(
                    """
                    INSERT INTO evaluation_runs (
                        id, paper_id, part_id, graded_hash, draft_snapshot, job_snapshot,
                        provider, model, status, summary, rationale, trigger_source, created_at
                    ) VALUES (50, 1, 30, 'abc123', 'Legacy sentence.', 'Legacy part job', 'openai', 'gpt-4.1', 'green', 'OK', 'Good', 'manual', ?)
                    """,
                    (now,),
                )
                conn.commit()
                self.assertEqual(conn.execute("PRAGMA user_version;").fetchone()[0], 0)
            finally:
                conn.close()
            os.chmod(legacy_db_path, 0o600)

            # Open with upgraded Database -> triggers additive migration inside BEGIN IMMEDIATE
            migrated_db = Database(legacy_db_path)
            self.assertEqual(migrated_db.get_schema_version(), SCHEMA_VERSION)
            self.assertEqual(stat.S_IMODE(legacy_db_path.stat().st_mode), 0o600)

            with migrated_db.read_conn() as rconn:
                paper_cols = {r["name"] for r in rconn.execute("PRAGMA table_info(papers);").fetchall()}
                part_cols = {r["name"] for r in rconn.execute("PRAGMA table_info(parts);").fetchall()}
                idx_names = {
                    r["name"]
                    for r in rconn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index';"
                    ).fetchall()
                }
            self.assertIn("template_id", paper_cols)
            self.assertIn("quote_verified_at", part_cols)
            self.assertIn("idx_eval_runs_paper_part", idx_names)
            self.assertIn("idx_parts_accuracy_status", idx_names)
            self.assertIn("idx_papers_template_id", idx_names)

            # Verify zero data loss across every Wave-1 table
            self.assertEqual(migrated_db.get_all_settings().get("example_slot"), "frontier")
            tree = migrated_db.get_paper_tree(1)
            self.assertEqual(tree["title"], "Wave 1 Paper")
            self.assertEqual(tree["template_id"], "")
            self.assertEqual(len(tree["readings"]), 1)
            self.assertEqual(tree["readings"][0]["content_text"], "Legacy extract")
            para = tree["sections"][0]["paragraphs"][0]
            self.assertEqual(para["job_rollup"]["status"], "satisfied")
            self.assertEqual(para["job_rollup"]["satisfied_parts"], 1)
            pt = para["parts"][0]
            self.assertEqual(pt["draft_text"], "Legacy sentence.")
            self.assertEqual(pt["coach_seq"], 3)
            self.assertEqual(pt["evaluation_count"], 1)
            self.assertIsNone(pt["quote_verified_at"])

            # Verify PRAGMA table_info idempotency even if user_version is reset to 0 while columns exist
            with migrated_db.write_tx() as wconn:
                wconn.execute("PRAGMA user_version = 0;")
            reopened = Database(legacy_db_path)
            self.assertEqual(reopened.get_schema_version(), SCHEMA_VERSION)
            self.assertEqual(stat.S_IMODE(legacy_db_path.stat().st_mode), 0o600)
            self.assertEqual(reopened.get_paper_tree(1)["sections"][0]["paragraphs"][0]["parts"][0]["draft_text"], "Legacy sentence.")

    def test_paragraph_job_rollup_and_single_grouped_evaluation_count_query(self) -> None:
        # Pure helper edge cases
        empty_rollup = compute_paragraph_job_rollup([])
        self.assertEqual(empty_rollup["status"], "not_started")
        self.assertEqual(empty_rollup["total_parts"], 0)
        self.assertEqual(empty_rollup["completion_pct"], 0)

        paper = self.db.create_paper("Rollup Test Paper", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. Rollup Sec", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Establish three premises.", init_children=False)
        self.assertEqual(para["job_rollup"]["status"], "not_started")
        self.assertEqual(para["job_rollup"]["total_parts"], 0)

        p1 = self.db.create_part(para["id"], job="Premise 1", draft_text="First premise sentence.")
        p2 = self.db.create_part(para["id"], job="Premise 2", draft_text="S1. S2. S3. S4.")
        p3 = self.db.create_part(para["id"], job="Premise 3", draft_text="")

        # Save coach feedback: p1 satisfied, p2 partial, p3 unstarted
        self.db.save_coach_result(
            p1["id"],
            0,
            {
                "job_state": "satisfied",
                "complete_for_job": True,
                "fulfilled": ["Premise 1 established."],
                "what_else_to_write": [],
                "sentence_note": "1 of 3 sentences.",
            },
        )
        self.db.save_coach_result(
            p2["id"],
            0,
            {
                "job_state": "partial",
                "complete_for_job": False,
                "fulfilled": ["Draft started."],
                "what_else_to_write": ["Tighten to 3 sentences and cite p. 518."],
                "sentence_note": "4 sentences exceeds budget.",
            },
        )

        # Record multiple evaluation runs on p1 and p2 (0 on p3)
        for i in range(3):
            self.db.record_accuracy_evaluation(
                paper_id=paper["id"],
                part_id=p1["id"],
                graded_hash=f"h1-{i}",
                draft_snapshot="First premise sentence.",
                job_snapshot="Premise 1",
                provider="openai",
                model="gpt-4.1",
                status="green",
                summary=f"Run {i}",
                rationale="Solid.",
                citations=[],
                quote_verifications=[],
                trigger_source="manual",
            )
        self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=p2["id"],
            graded_hash="h2-0",
            draft_snapshot="S1. S2. S3. S4.",
            job_snapshot="Premise 2",
            provider="openai",
            model="gpt-4.1",
            status="yellow",
            summary="Needs citation",
            rationale="Add page marker.",
            citations=[],
            quote_verifications=[],
            trigger_source="manual",
        )

        # Verify paragraph helpers hydrate job_rollup
        updated_para = self.db.update_paragraph(para["id"], job="Establish three concise premises.")
        rollup = updated_para["job_rollup"]
        self.assertEqual(rollup["status"], "partial")
        self.assertEqual(rollup["total_parts"], 3)
        self.assertEqual(rollup["drafted_parts"], 2)
        self.assertEqual(rollup["satisfied_parts"], 1)
        self.assertEqual(rollup["partial_parts"], 1)
        self.assertEqual(rollup["not_started_parts"], 1)
        self.assertEqual(rollup["over_budget_parts"], 1)
        self.assertEqual(rollup["completion_pct"], 33)
        self.assertEqual(rollup["next_part_id"], p2["id"])
        self.assertEqual(rollup["remaining_items"][0], "Tighten to 3 sentences and cite p. 518.")
        self.assertIn("Premise 3", rollup["remaining_items"])

        moved_para = self.db.move_paragraph(para["id"], position=0)
        self.assertEqual(moved_para["job_rollup"]["satisfied_parts"], 1)

        # Verify get_paper_tree executes only ONE grouped query against evaluation_runs (no N+1)
        eval_queries: list[str] = []
        orig_open = self.db._open_connection

        def traced_open() -> sqlite3.Connection:
            c = orig_open()
            c.set_trace_callback(lambda sql: eval_queries.append(sql) if "evaluation_runs" in sql else None)
            return c

        self.db._open_connection = traced_open  # type: ignore[method-assign]
        try:
            tree = self.db.get_paper_tree(paper["id"])
        finally:
            self.db._open_connection = orig_open  # type: ignore[method-assign]

        self.assertEqual(len(eval_queries), 1)
        self.assertIn("GROUP BY part_id", eval_queries[0])

        parts_out = tree["sections"][0]["paragraphs"][0]["parts"]
        self.assertEqual([pt["evaluation_count"] for pt in parts_out], [3, 1, 0])
        self.assertEqual(tree["sections"][0]["paragraphs"][0]["job_rollup"]["satisfied_parts"], 1)

        # Completing all 3 parts transitions paragraph rollup to satisfied (100%)
        self.db.update_part(p2["id"], draft_text="Concise premise two.")
        self.db.update_part(p3["id"], draft_text="Concise premise three.")
        for pid in (p2["id"], p3["id"]):
            self.db.save_coach_result(
                pid,
                self.db.get_part(pid)["coach_seq"],
                {
                    "job_state": "satisfied",
                    "complete_for_job": True,
                    "fulfilled": ["Done"],
                    "what_else_to_write": [],
                    "sentence_note": "On budget.",
                },
            )
        final_rollup = self.db.get_paragraph_rollup(para["id"])
        self.assertEqual(final_rollup["status"], "satisfied")
        self.assertEqual(final_rollup["completion_pct"], 100)
        self.assertEqual(final_rollup["over_budget_parts"], 0)
        self.assertIsNone(final_rollup["next_part_id"])


if __name__ == "__main__":
    unittest.main()
