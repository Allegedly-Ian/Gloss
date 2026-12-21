"""Tests for SQLite schema, 0600 file permissions, hierarchy CRUD/reordering, readings cascade, and outline I/O."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import tempfile
import threading
import unittest
from pathlib import Path

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import SCHEMA_VERSION, Database, NotFoundError, ValidationError, compute_paragraph_job_rollup
from gloss.export import render_paper_latex, render_paper_markdown, strip_leading_section_number
from gloss.outline_io import (
    _classify_messy_line,
    export_outline_json,
    parse_outline,
    parse_raw_outline_deterministic,
    summarize_outline_tree,
)
from gloss.seed import (
    SAMPLE_PAPER_TREE,
    ensure_seeded,
    list_templates,
    seed_sample_paper,
)
from gloss.server import AppContext
from tests.helpers import MockLLMServer, build_authentic_wave1_data_dir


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
                para_cols = {r["name"] for r in rconn.execute("PRAGMA table_info(paragraphs);").fetchall()}
                part_cols = {r["name"] for r in rconn.execute("PRAGMA table_info(parts);").fetchall()}
                idx_names = {
                    r["name"]
                    for r in rconn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index';"
                    ).fetchall()
                }
            self.assertIn("template_id", paper_cols)
            self.assertIn("rollup_feedback", para_cols)
            self.assertIn("rollup_hash", para_cols)
            self.assertIn("rollup_checked_at", para_cols)
            self.assertIn("quote_verified_at", part_cols)
            self.assertIn("quote_checked_at", part_cols)
            self.assertIn("idx_eval_runs_paper_part", idx_names)
            self.assertIn("idx_parts_accuracy_status", idx_names)
            self.assertIn("idx_papers_template_id", idx_names)

            # Verify zero data loss across every Wave-1 table
            self.assertEqual(migrated_db.get_all_settings().get("example_slot"), "frontier")
            tree = migrated_db.get_paper_tree(1)
            self.assertEqual(tree["title"], "Wave 1 Paper")
            self.assertEqual(tree["template_id"], "")
            self.assertEqual(tree["over_budget_part_count"], 0)
            self.assertEqual(len(tree["readings"]), 1)
            self.assertEqual(tree["readings"][0]["content_text"], "Legacy extract")
            para = tree["sections"][0]["paragraphs"][0]
            self.assertEqual(para["job_rollup"]["status"], "satisfied")
            self.assertEqual(para["job_rollup"]["rollup_state"], "satisfied")
            self.assertEqual(para["job_rollup"]["coverage_ratio"], 1.0)
            self.assertEqual(para["job_rollup"]["remaining_gaps"], [])
            self.assertEqual(para["job_rollup"]["satisfied_parts"], 1)
            self.assertIsNone(para["rollup_feedback"])
            self.assertEqual(para["rollup_hash"], "")
            self.assertIsNone(para["rollup_checked_at"])
            pt = para["parts"][0]
            self.assertEqual(pt["draft_text"], "Legacy sentence.")
            self.assertEqual(pt["coach_seq"], 3)
            self.assertEqual(pt["evaluation_count"], 1)
            self.assertIsNone(pt["quote_verified_at"])
            self.assertIsNone(pt["quote_checked_at"])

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

    def test_part_split_merge_reading_preservation_and_insert_bridge(self) -> None:
        paper = self.db.create_paper("Split Merge Paper", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. Mechanics", init_children=False)
        p1 = self.db.create_paragraph(sec["id"], job="Para One", init_children=False)
        p2 = self.db.create_paragraph(sec["id"], job="Para Two", init_children=False)

        pt1 = self.db.create_part(
            p1["id"],
            job="Define bucket experiment.",
            draft_text=(
                "W. V. O. Quine (1948, p. 21) notes ontological costs. "
                "Newton's bucket spins relative to flat water. "
                "Later friction brings co-rotation. "
                "Water climbs the walls into a concave paraboloid."
            ),
        )
        self.assertEqual(pt1["sentence_count"], 4)
        self.db.save_coach_result(
            pt1["id"],
            0,
            {
                "job_state": "partial",
                "complete_for_job": False,
                "fulfilled": ["Started"],
                "what_else_to_write": ["Trim to 3 sentences"],
                "sentence_note": "4 sentences exceeds budget.",
            },
        )
        r_pt1 = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="part",
            scope_id=pt1["id"],
            doc_id="newton-principia",
            doc_title="Newton Principia",
            kind="pages",
            locator="p. 10",
            content_text="Scholium text",
        )
        other_para_part = self.db.create_part(p2["id"], job="Other para part", draft_text="Separate.")

        # Out-of-range split rejections
        for bad_kwargs in (
            {"sentence_index": 0},
            {"sentence_index": 4},
            {"sentence_index": -1},
            {"split_at": 0},
            {"split_at": 9999},
            {"sentence_index": 1, "split_at": 10},
        ):
            with self.assertRaises(ValidationError):
                self.db.split_part(pt1["id"], **bad_kwargs)

        # Split at sentence_index=2 -> 2 sentences + 2 sentences, bumps coach_seq, clears coach_feedback
        seq_before = self.db.get_part(pt1["id"])["coach_seq"]
        split_res = self.db.split_part(pt1["id"], sentence_index=2)
        left_pt = split_res["left_part"]
        right_pt = split_res["right_part"]
        self.assertEqual(left_pt["id"], pt1["id"])
        self.assertEqual(left_pt["sentence_count"], 2)
        self.assertEqual(right_pt["sentence_count"], 2)
        self.assertEqual(left_pt["position"], 0)
        self.assertEqual(right_pt["position"], 1)
        self.assertGreater(left_pt["coach_seq"], seq_before)
        self.assertIsNone(left_pt["coach_feedback"])
        self.assertIn("Newton's bucket spins", left_pt["draft_text"])
        self.assertIn("Later friction", right_pt["draft_text"])

        # Smart midpoint split on right_pt (2 sentences -> 1 + 1)
        split2 = self.db.split_part(right_pt["id"])
        mid_pt = split2["left_part"]
        tail_pt = split2["right_part"]
        self.assertEqual(mid_pt["sentence_count"], 1)
        self.assertEqual(tail_pt["sentence_count"], 1)

        # Verify contiguous 0..2 positions
        tree = self.db.get_paper_tree(paper["id"])
        p1_parts = tree["sections"][0]["paragraphs"][0]["parts"]
        self.assertEqual([pt["id"] for pt in p1_parts], [left_pt["id"], mid_pt["id"], tail_pt["id"]])
        self.assertEqual([pt["position"] for pt in p1_parts], [0, 1, 2])

        # Split by char offset on a 1-sentence part + empty-part rejection
        char_part = self.db.create_part(p2["id"], job="Char split", draft_text="Alpha clause; beta clause.")
        cs = self.db.split_part(char_part["id"], split_at=13)
        self.assertEqual(cs["left_part"]["draft_text"], "Alpha clause;")
        self.assertEqual(cs["right_part"]["draft_text"], "beta clause.")

        empty_part = self.db.create_part(p2["id"], job="Empty part", draft_text="   ")
        with self.assertRaises(ValidationError):
            self.db.split_part(empty_part["id"])

        # Attach a part-scoped reading to mid_pt and set coach_feedback on both left_pt and mid_pt
        r_mid = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="part",
            scope_id=mid_pt["id"],
            doc_id="earman-1989",
            doc_title="Earman (1989)",
            kind="pages",
            locator="p. 46",
            content_text="Symmetry principle.",
        )
        self.db.save_coach_result(
            left_pt["id"],
            left_pt["coach_seq"],
            {
                "job_state": "satisfied",
                "complete_for_job": True,
                "fulfilled": ["Done"],
                "what_else_to_write": [],
                "sentence_note": "Good.",
            },
        )

        # Non-adjacent and cross-paragraph merges must raise ValidationError
        with self.assertRaises(ValidationError):
            self.db.merge_parts(left_pt["id"], target_part_id=tail_pt["id"])
        with self.assertRaises(ValidationError):
            self.db.merge_parts(left_pt["id"], target_part_id=other_para_part["id"])
        with self.assertRaises(ValidationError):
            self.db.merge_parts(left_pt["id"], direction="prev")
        with self.assertRaises(ValidationError):
            self.db.merge_parts(tail_pt["id"], direction="next")
        with self.assertRaises(ValidationError):
            self.db.merge_parts(left_pt["id"], target_part_id=left_pt["id"])

        # Merge mid_pt UP into left_pt via direction='prev': re-binds r_mid -> left_pt before deletion!
        seq_left_pre = self.db.get_part(left_pt["id"])["coach_seq"]
        merge_res = self.db.merge_parts(mid_pt["id"], direction="prev")
        self.assertEqual(merge_res["surviving_part_id"], left_pt["id"])
        self.assertEqual(merge_res["absorbed_part_id"], mid_pt["id"])
        self.assertEqual(merge_res["rebound_readings_count"], 1)
        merged_pt = merge_res["part"]
        self.assertGreater(merged_pt["coach_seq"], seq_left_pre)
        self.assertIsNone(merged_pt["coach_feedback"])
        self.assertEqual(merged_pt["sentence_count"], 3)
        self.assertIn("Later friction", merged_pt["draft_text"])

        # Absorbed part is deleted, BOTH part-scoped readings now belong to surviving left_pt!
        with self.assertRaises(NotFoundError):
            self.db.get_part(mid_pt["id"])
        rebound_r = self.db.get_reading(r_mid["id"])
        self.assertEqual(rebound_r["scope_type"], "part")
        self.assertEqual(rebound_r["scope_id"], left_pt["id"])
        orig_r = self.db.get_reading(r_pt1["id"])
        self.assertEqual(orig_r["scope_id"], left_pt["id"])
        cascaded_ids = [r["id"] for r in self.db.list_readings(paper["id"], part_id=left_pt["id"])]
        self.assertEqual(cascaded_ids, [r_pt1["id"], r_mid["id"]])

        # Insert bridge before and after preserves contiguous positions 0..N-1
        br_before, _ = self.db.insert_bridge_part(left_pt["id"], placement="before", job="Intro bridge")
        br_after, _ = self.db.insert_bridge_part(left_pt["id"], placement="after", job="Mid bridge")
        p1_after = self.db.get_paper_tree(paper["id"])["sections"][0]["paragraphs"][0]["parts"]
        self.assertEqual(
            [pt["id"] for pt in p1_after],
            [br_before["id"], left_pt["id"], br_after["id"], tail_pt["id"]],
        )
        self.assertEqual([pt["position"] for pt in p1_after], [0, 1, 2, 3])

    def test_messy_raw_outline_deterministic_parser_and_replace_preserves_paper_readings(self) -> None:
        # 1. Roman numerals + lettered paragraphs + numbered/bulleted parts
        roman_raw = """Title: Spacetime Ontology Notes
Thesis: Metric essentialism collapses into structuralism.

I. The Hole Argument
  A. Define manifold substantivalism
    1. Identify spacetime with bare manifold M.
    2. Define active hole diffeomorphism d on open region H.
  B. Derive indeterminism via Leibniz Equivalence
    - State Leibniz Equivalence.
    - Explain why denying it yields underdetermination inside H.

II. Maudlin's Metric Essentialist Reply
  A. Essential metric relations block hole worlds
    - Present Maudlin's (1988) metric essentialism.
    - Show hole-dragged models are mere relabelings.
"""
        t_roman = parse_raw_outline_deterministic(roman_raw)
        self.assertEqual(t_roman["title"], "Spacetime Ontology Notes")
        self.assertEqual(t_roman["thesis"], "Metric essentialism collapses into structuralism.")
        self.assertEqual(summarize_outline_tree(t_roman), {"section_count": 2, "paragraph_count": 3, "part_count": 6})
        self.assertEqual(t_roman["sections"][0]["title"], "I. The Hole Argument")

        # 2. 3-level indented bullets
        bullets_raw = """- Setup and Bucket Stages
  - Contrast Cartesian relationism with bucket spin
    - State Descartes's local-contiguity definition.
    - Contrast flat water at start with concave water at co-rotation.
- Neo-Newtonian Spacetime
  - Replace absolute velocity with affine connection
    - Define straight inertial trajectories.
"""
        t_bul = parse_raw_outline_deterministic(bullets_raw)
        self.assertEqual(summarize_outline_tree(t_bul), {"section_count": 2, "paragraph_count": 2, "part_count": 3})

        # 3. Pure prose notes split via split_academic_sentences
        prose_raw = """Thesis: Presentism struggles with Minkowski spacetime.

Einstein's light-signal synchrony makes distant simultaneity frame-relative (cf. Einstein 1905, sec. 1). Events at spacelike separation reverse order under Lorentz boosts.

Putnam (1967, p. 242) leverages tilted hyperplanes to deduce eternalism. Stein (1991) replies via the invariant past light cone.
"""
        t_prose = parse_raw_outline_deterministic(prose_raw, fallback_title="Relativity Notes")
        self.assertEqual(t_prose["thesis"], "Presentism struggles with Minkowski spacetime.")
        self.assertEqual(summarize_outline_tree(t_prose), {"section_count": 1, "paragraph_count": 2, "part_count": 4})

        # 4. Atomic apply_parsed_outline: append vs replace reading preservation
        paper = self.db.create_paper("Existing Paper", init_structure=True)
        orig_sec = paper["sections"][0]
        orig_para = orig_sec["paragraphs"][0]
        orig_part = orig_para["parts"][0]

        r_paper = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="paper",
            scope_id=paper["id"],
            doc_id="paper-doc",
            doc_title="Paper Root",
            kind="pages",
            locator="p. 1",
            content_text="Keep me!",
        )
        r_sec = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="section",
            scope_id=orig_sec["id"],
            doc_id="sec-doc",
            doc_title="Sec Doc",
            kind="pages",
            locator="p. 2",
            content_text="Delete on replace",
        )
        r_para = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="paragraph",
            scope_id=orig_para["id"],
            doc_id="para-doc",
            doc_title="Para Doc",
            kind="pages",
            locator="p. 3",
            content_text="Delete on replace",
        )
        r_part = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="part",
            scope_id=orig_part["id"],
            doc_id="part-doc",
            doc_title="Part Doc",
            kind="pages",
            locator="p. 4",
            content_text="Delete on replace",
        )

        # Append preserves existing sections and all 4 readings
        appended, del_append = self.db.apply_parsed_outline(paper["id"], t_bul, strategy="append")
        self.assertEqual(del_append, 0)
        self.assertEqual(len(appended["sections"]), 3)
        self.assertEqual([s["position"] for s in appended["sections"]], [0, 1, 2])
        self.assertEqual(len(self.db.list_readings(paper["id"])), 4)

        # Replace atomically deletes section/paragraph/part readings while preserving paper-scoped readings!
        replaced, del_replace = self.db.apply_parsed_outline(paper["id"], t_roman, strategy="replace")
        self.assertEqual(del_replace, 3)
        self.assertEqual(len(replaced["sections"]), 2)
        self.assertEqual([s["position"] for s in replaced["sections"]], [0, 1])
        remaining_readings = self.db.list_readings(paper["id"])
        self.assertEqual([r["id"] for r in remaining_readings], [r_paper["id"]])
        for gone_id in (r_sec["id"], r_para["id"], r_part["id"]):
            with self.assertRaises(NotFoundError):
                self.db.get_reading(gone_id)

    def test_all_three_physics_to_metaphysics_templates_and_unknown_rejection(self) -> None:
        # SAMPLE_PAPER_TREE remains Hole Argument with 18 parts
        self.assertIn("Hole Argument", SAMPLE_PAPER_TREE["title"])
        templates = list_templates()
        self.assertEqual(
            [t["id"] for t in templates],
            ["hole_argument", "newtons_bucket", "relativity_eternalism"],
        )
        for tpl in templates:
            self.assertEqual(tpl["section_count"], 3)
            self.assertEqual(tpl["paragraph_count"], 6)
            self.assertEqual(tpl["part_count"], 18)

            created = seed_sample_paper(self.db, template_id=tpl["id"])
            self.assertEqual(created["template_id"], tpl["id"])
            self.assertEqual(len(created["sections"]), 3)
            self.assertEqual(created["part_count"], 18)
            self.assertGreaterEqual(created["drafted_part_count"], 2)

        with self.assertRaises(ValidationError):
            seed_sample_paper(self.db, template_id="nonexistent_template")

    def test_annotated_and_clean_exports_with_deduplicated_footnotes_and_latex_escaping(self) -> None:
        paper = self.db.create_paper(
            title="Curvature & Metric_1 (100% $g_{ab}$ #2 ~ ^ \\)",
            thesis="Spacetime's 100% symmetry & $T_{ab}$ refute bare_points #1 ~ ^ \\.",
            author="E. Noether & H. Weyl_Jr",
            init_structure=False,
        )
        sec = self.db.create_section(
            paper["id"],
            "1. Gauge & Covariance_Test 50% #sec",
            job="Isolate diffeomorphic symmetry & 100% $g_{ab}$ invariance_check.",
            init_children=False,
        )
        para = self.db.create_paragraph(
            sec["id"],
            job="Show Leibniz_Equivalence & $d^*g$ tension #para (50% ~ ^ \\).",
            init_children=False,
        )
        pt1 = self.db.create_part(
            para["id"],
            job="State Leibniz_Equivalence & quote Earman_Norton #pt1.",
            draft_text='Earman & Norton argue "Diffeomorphic models represent the same physical situation" at 100% $g$ precision.',
        )
        pt2 = self.db.create_part(
            para["id"],
            job="Derive 50% indeterminism_gap #pt2.",
            draft_text="",
        )

        # Record accuracy evaluation with citations & verified quotes containing LaTeX specials
        # Note: both verified quote and accuracy citation reference Earman & Norton (1987), p. 518 -> must deduplicate!
        self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=pt1["id"],
            graded_hash="hash-export-1",
            draft_snapshot=pt1["draft_text"],
            job_snapshot=pt1["job"],
            provider="openai",
            model="gpt-4.1",
            status="green",
            summary="Verified 100% exact & accurate_match #ok $g$.",
            rationale="Confirmed against p. 518.",
            citations=[
                {
                    "source": "Earman & Norton (1987)",
                    "locator": "p. 518",
                    "note": "100% exact_note & #cit",
                },
                {
                    "source": "Maudlin_1988",
                    "locator": "pp. 86-88",
                    "note": "Metric essentialism ~ ^ \\",
                },
            ],
            quote_verifications=[
                {
                    "quote": "Diffeomorphic models represent the same physical situation",
                    "best_match": "exact",
                    "matched_doc_id": "earman-norton-1987",
                    "matched_doc_title": "Earman & Norton (1987)",
                    "page": "518",
                }
            ],
            trigger_source="manual",
        )
        # Attach duplicate part-scoped reading (same Earman & Norton p. 518) + distinct section & paper readings
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="part",
            scope_id=pt1["id"],
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            kind="pages",
            locator="p. 518",
            content_text="Exact p. 518 extract",
        )
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="section",
            scope_id=sec["id"],
            doc_id="norton-2019",
            doc_title="Norton_2019 & Holes",
            kind="pages",
            locator="pp. 12-14",
            content_text="Section extract",
        )
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="paper",
            scope_id=paper["id"],
            doc_id="earman-1989",
            doc_title="Earman 1989 $World$",
            kind="pages",
            locator="p. 175",
            content_text="Paper extract",
        )

        tree = self.db.get_paper_tree(paper["id"])

        # 1. Backward-compatible clean Markdown without footnotes omits outline annotations & footnotes
        clean_md = render_paper_markdown(tree)
        self.assertNotIn("Section Job:", clean_md)
        self.assertNotIn("[^1]", clean_md)

        # 2. Clean Markdown WITH footnotes deduplicates Earman & Norton p. 518 into ONE footnote [^1]
        clean_fn_md = render_paper_markdown(tree, mode="clean", include_footnotes=True)
        self.assertIn("[^1]", clean_fn_md)
        self.assertIn("[^1]: Earman & Norton (1987), p. 518 (verified exact quote)", clean_fn_md)
        self.assertEqual(clean_fn_md.count("Earman & Norton (1987), p. 518"), 1)
        self.assertIn("[^2]: Maudlin_1988, pp. 86-88", clean_fn_md)
        self.assertIn("Norton_2019 & Holes, pp. 12-14", clean_fn_md)
        self.assertIn("Earman 1989 $World$, p. 175", clean_fn_md)

        # 3. Annotated Markdown includes Thesis, Section/Paragraph/Part jobs, accuracy verdict, and footnotes
        ann_md = render_paper_markdown(
            tree,
            include_placeholders=True,
            mode="annotated",
            include_footnotes=True,
        )
        self.assertIn("> **Thesis:**", ann_md)
        self.assertIn("> **Section Job:**", ann_md)
        self.assertIn("> **Paragraph Job:**", ann_md)
        self.assertIn("#### Part 1.1.1 [green, 1 sent.]", ann_md)
        self.assertIn("- **Part Job:**", ann_md)
        self.assertIn("- **Accuracy (GREEN):**", ann_md)
        self.assertIn("[TODO: Derive 50% indeterminism_gap #pt2.]", ann_md)
        self.assertEqual(ann_md.count("Earman & Norton (1987), p. 518"), 1)

        # 4. Annotated LaTeX with footnotes escapes EVERY dynamic string cleanly via escape_latex()
        ann_tex = render_paper_latex(
            tree,
            include_placeholders=True,
            mode="annotated",
            include_footnotes=True,
        )
        self.assertIn(r"\documentclass[12pt]{article}", ann_tex)
        self.assertIn(r"\textbf{Thesis:}", ann_tex)
        self.assertIn(r"\textbf{Section Job:}", ann_tex)
        self.assertIn(r"\textbf{Paragraph Job:}", ann_tex)
        self.assertIn(r"\textbf{Part Job:}", ann_tex)
        self.assertIn(r"Accuracy (GREEN): Verified 100\% exact \& accurate\_match \#ok \$g\$.", ann_tex)
        self.assertIn(r"\footnote{Earman \& Norton (1987), p. 518 (verified exact quote)}", ann_tex)
        self.assertIn(r"\footnote{Maudlin\_1988, pp. 86-88 (Metric essentialism \textasciitilde{} \textasciicircum{} \textbackslash{})}", ann_tex)
        self.assertIn(r"\footnote{Norton\_2019 \& Holes, pp. 12-14}", ann_tex)
        self.assertIn(r"\footnote{Earman 1989 \$World\$, p. 175}", ann_tex)
        # Deduplicated: only 1 LaTeX footnote for Earman & Norton p. 518
        self.assertEqual(ann_tex.count(r"Earman \& Norton (1987), p. 518"), 1)
        # No unescaped special characters (% & $ # _) anywhere in generated LaTeX
        import re as _re

        self.assertIsNone(
            _re.search(r"(?<!\\)[%&$#_]", ann_tex),
            f"Found unescaped LaTeX special character in:\n{ann_tex}",
        )
        self.assertIn(r"\#pt1", ann_tex)
        self.assertIn(r"Metric\_1", ann_tex)
        self.assertIn(r"100\%", ann_tex)
        self.assertIn(r"\$g\_\{ab\}\$", ann_tex)

        with self.assertRaises(ValidationError):
            render_paper_markdown(tree, mode="invalid_mode")
        with self.assertRaises(ValidationError):
            render_paper_latex(tree, mode="invalid_mode")

    def test_v2_to_v3_migration_and_coach_seq_paragraph_context_save_rollup(self) -> None:
        """Upgrade a user_version=2 DB cleanly to SCHEMA_VERSION=3 and verify new DB helpers."""
        v2_sql = """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL, thesis TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '',
            template_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            title TEXT NOT NULL, job TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE paragraphs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE parts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paragraph_id INTEGER NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '', example_text TEXT NOT NULL DEFAULT '',
            draft_text TEXT NOT NULL DEFAULT '', sentence_count INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL,
            accuracy_status TEXT NOT NULL DEFAULT 'ungraded',
            accuracy_summary TEXT NOT NULL DEFAULT '', accuracy_rationale TEXT NOT NULL DEFAULT '',
            accuracy_citations TEXT NOT NULL DEFAULT '[]', quote_verifications TEXT NOT NULL DEFAULT '[]',
            quote_verified_at TEXT, accuracy_checked_at TEXT, last_graded_hash TEXT NOT NULL DEFAULT '',
            coach_feedback TEXT, coach_seq INTEGER NOT NULL DEFAULT 0, coach_checked_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            scope_type TEXT NOT NULL, scope_id INTEGER NOT NULL, doc_id TEXT NOT NULL,
            doc_title TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, locator TEXT NOT NULL DEFAULT '',
            query_params TEXT NOT NULL DEFAULT '{}', content_text TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL
        );
        CREATE TABLE evaluation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
            graded_hash TEXT NOT NULL, draft_snapshot TEXT NOT NULL, job_snapshot TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL,
            summary TEXT NOT NULL, rationale TEXT NOT NULL,
            citations_json TEXT NOT NULL DEFAULT '[]', quote_verifications_json TEXT NOT NULL DEFAULT '[]',
            trigger_source TEXT NOT NULL DEFAULT 'manual', created_at TEXT NOT NULL
        );
        PRAGMA user_version = 2;
        """
        with tempfile.TemporaryDirectory(prefix="gloss-v2-mig-") as tmpdir:
            v2_path = Path(tmpdir) / "v2.db"
            now = "2026-02-01T12:00:00.000+00:00"
            conn = sqlite3.connect(str(v2_path))
            try:
                conn.executescript(v2_sql)
                conn.execute(
                    "INSERT INTO papers (id, title, thesis, author, template_id, created_at, updated_at) VALUES (1, 'V2 Paper', 'T', 'A', 'hole_argument', ?, ?)",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO sections (id, paper_id, title, job, position, created_at, updated_at) VALUES (10, 1, '1. Sec', 'Sec job', 0, ?, ?)",
                    (now, now),
                )
                conn.execute(
                    "INSERT INTO paragraphs (id, section_id, job, position, created_at, updated_at) VALUES (20, 10, 'Para job', 0, ?, ?)",
                    (now, now),
                )
                conn.execute(
                    """
                    INSERT INTO parts (
                        id, paragraph_id, job, draft_text, sentence_count, position,
                        quote_verified_at, coach_seq, created_at, updated_at
                    ) VALUES (30, 20, 'Part 1 job', 'S1. S2. S3. S4.', 4, 0, ?, 5, ?, ?)
                    """,
                    (now, now, now),
                )
                conn.commit()
            finally:
                conn.close()
            os.chmod(v2_path, 0o600)

            upgraded = Database(v2_path)
            self.assertEqual(upgraded.get_schema_version(), SCHEMA_VERSION)
            self.assertGreaterEqual(SCHEMA_VERSION, 3)
            self.assertEqual(stat.S_IMODE(v2_path.stat().st_mode), 0o600)

            # Backfilled quote_checked_at from quote_verified_at, preserved coach_seq & over_budget_part_count
            self.assertEqual(upgraded.get_part_coach_seq(30), 5)
            with self.assertRaises(NotFoundError):
                upgraded.get_part_coach_seq(999999)

            tree = upgraded.get_paper_tree(1)
            self.assertEqual(tree["over_budget_part_count"], 1)
            pt = tree["sections"][0]["paragraphs"][0]["parts"][0]
            self.assertEqual(pt["quote_verified_at"], now)
            self.assertEqual(pt["quote_checked_at"], now)

            # get_paragraph_context & save_paragraph_rollup lifecycle
            p2 = upgraded.create_part(20, job="Part 2 job", draft_text="Concise second sentence.")
            upgraded.save_coach_result(
                p2["id"],
                0,
                {
                    "job_state": "satisfied",
                    "complete_for_job": True,
                    "fulfilled": ["Part 2 complete."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences.",
                },
            )
            pctx = upgraded.get_paragraph_context(20)
            self.assertEqual(pctx["paper"]["id"], 1)
            self.assertEqual(pctx["section"]["id"], 10)
            self.assertEqual(len(pctx["parts"]), 2)
            rollup = pctx["rollup"]
            self.assertEqual(rollup["rollup_state"], "partial")
            self.assertEqual(rollup["total_parts"], 2)
            self.assertEqual(rollup["drafted_parts"], 2)
            self.assertEqual(rollup["satisfied_parts"], 1)
            self.assertEqual(rollup["over_budget_parts"], 1)
            self.assertEqual(rollup["coverage_ratio"], 0.5)
            self.assertEqual(rollup["remaining_gaps"], ["Part 1 job"])
            self.assertTrue(pctx["paragraph"]["rollup_stale"])

            # Persist AI rollup feedback with current_rollup_hash -> clears rollup_stale
            ai_fb = {
                "rollup_state": "partial",
                "status": "partial",
                "summary": "Part 2 is complete; Part 1 exceeds the 3-sentence budget.",
                "fulfilled_aspects": ["Part 2 complete."],
                "remaining_gaps": ["Trim Part 1 to 3 sentences."],
                "coherence_note": "Good link to Part 2.",
            }
            saved_para = upgraded.save_paragraph_rollup(20, ai_fb, pctx["current_rollup_hash"])
            self.assertEqual(saved_para["rollup_feedback"], ai_fb)
            self.assertEqual(saved_para["rollup_hash"], pctx["current_rollup_hash"])
            self.assertIsNotNone(saved_para["rollup_checked_at"])
            self.assertFalse(saved_para["rollup_stale"])

            # Editing Part 1 draft flips rollup_stale back to True automatically
            upgraded.update_part(30, draft_text="Trimmed to one clean sentence.")
            refreshed_ctx = upgraded.get_paragraph_context(20)
            self.assertTrue(refreshed_ctx["paragraph"]["rollup_stale"])
            self.assertNotEqual(refreshed_ctx["current_rollup_hash"], saved_para["rollup_hash"])

            with self.assertRaises(NotFoundError):
                upgraded.get_paragraph_context(999999)
            with self.assertRaises(NotFoundError):
                upgraded.save_paragraph_rollup(999999, ai_fb, "h")

    def test_fresh_and_upgraded_wave1_schemas_match_template_slugs_and_export_aliases(self) -> None:
        """Verify fresh vs upgraded Wave-1 DB schemas match, quote timestamps clear, and aliases work."""
        wave1_sql = """
        CREATE TABLE settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE papers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL,
            thesis TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            title TEXT NOT NULL, job TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE paragraphs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE parts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paragraph_id INTEGER NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '', example_text TEXT NOT NULL DEFAULT '',
            draft_text TEXT NOT NULL DEFAULT '', sentence_count INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL,
            accuracy_status TEXT NOT NULL DEFAULT 'ungraded',
            accuracy_summary TEXT NOT NULL DEFAULT '', accuracy_rationale TEXT NOT NULL DEFAULT '',
            accuracy_citations TEXT NOT NULL DEFAULT '[]', quote_verifications TEXT NOT NULL DEFAULT '[]',
            accuracy_checked_at TEXT, last_graded_hash TEXT NOT NULL DEFAULT '',
            coach_feedback TEXT, coach_seq INTEGER NOT NULL DEFAULT 0, coach_checked_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            scope_type TEXT NOT NULL, scope_id INTEGER NOT NULL, doc_id TEXT NOT NULL,
            doc_title TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, locator TEXT NOT NULL DEFAULT '',
            query_params TEXT NOT NULL DEFAULT '{}', content_text TEXT NOT NULL DEFAULT '',
            fetched_at TEXT NOT NULL
        );
        CREATE TABLE evaluation_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
            graded_hash TEXT NOT NULL, draft_snapshot TEXT NOT NULL, job_snapshot TEXT NOT NULL,
            provider TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL,
            summary TEXT NOT NULL, rationale TEXT NOT NULL,
            citations_json TEXT NOT NULL DEFAULT '[]', quote_verifications_json TEXT NOT NULL DEFAULT '[]',
            trigger_source TEXT NOT NULL DEFAULT 'manual', created_at TEXT NOT NULL
        );
        """
        tables = (
            "settings",
            "papers",
            "sections",
            "paragraphs",
            "parts",
            "readings",
            "evaluation_runs",
        )
        with tempfile.TemporaryDirectory(prefix="gloss-schema-sync-") as tmpdir:
            w1_path = Path(tmpdir) / "wave1.db"
            fresh_path = Path(tmpdir) / "fresh.db"
            conn = sqlite3.connect(str(w1_path))
            try:
                conn.executescript(wave1_sql)
                conn.commit()
            finally:
                conn.close()

            upgraded_db = Database(w1_path)
            fresh_db = Database(fresh_path)
            self.assertEqual(upgraded_db.get_schema_version(), fresh_db.get_schema_version())

            for tbl in tables:
                with upgraded_db.read_conn() as uconn, fresh_db.read_conn() as fconn:
                    u_cols = {str(r["name"]) for r in uconn.execute(f"PRAGMA table_info({tbl});").fetchall()}
                    f_cols = {str(r["name"]) for r in fconn.execute(f"PRAGMA table_info({tbl});").fetchall()}
                self.assertEqual(u_cols, f_cols, f"Column mismatch on table '{tbl}'")

            # Verify quote_verified_at & quote_checked_at clear on empty draft in update_part and prepare_coach_request
            paper = fresh_db.create_paper(title="Clear Test", init_structure=True)
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
            fresh_db.update_part(part_id, draft_text='A "sufficiently long philosophical quotation here."')
            stale, saved_pt = fresh_db.save_part_quote_verifications(
                part_id,
                expected_draft_text='A "sufficiently long philosophical quotation here."',
                quote_verifications=[{"quote": "sufficiently long philosophical quotation here.", "best_match": "exact"}],
            )
            self.assertFalse(stale)
            self.assertIsNotNone(saved_pt["quote_verified_at"])
            self.assertIsNotNone(saved_pt["quote_checked_at"])

            cleared_upd = fresh_db.update_part(part_id, draft_text="   ")
            self.assertIsNone(cleared_upd["quote_verified_at"])
            self.assertIsNone(cleared_upd["quote_checked_at"])
            self.assertEqual(cleared_upd["quote_verifications"], [])

            fresh_db.update_part(part_id, draft_text='Another "sufficiently long philosophical quotation here."')
            fresh_db.save_part_quote_verifications(
                part_id,
                expected_draft_text='Another "sufficiently long philosophical quotation here."',
                quote_verifications=[{"quote": "sufficiently long philosophical quotation here.", "best_match": "exact"}],
            )
            fresh_db.save_coach_result(
                part_id,
                fresh_db.get_part_coach_seq(part_id),
                {"job_state": "partial", "what_else_to_write": ["Keep going."]},
                had_nonempty_draft=True,
            )
            is_stale, _, ctx = fresh_db.prepare_coach_request(part_id, draft_text="", seq=None)
            self.assertFalse(is_stale)
            self.assertIsNone(ctx["part"]["quote_verified_at"])
            self.assertIsNone(ctx["part"]["quote_checked_at"])
            self.assertEqual(ctx["part"]["quote_verifications"], [])
            self.assertIsNone(ctx["part"]["coach_feedback"])
            self.assertIsNone(ctx["part"]["coach_checked_at"])

            # Hyphenated template slugs normalize identically to underscore IDs
            for hyphen_slug, canon_id in (
                ("hole-argument", "hole_argument"),
                ("newtons-bucket", "newtons_bucket"),
                ("relativity-eternalism", "relativity_eternalism"),
            ):
                created = seed_sample_paper(fresh_db, template_id=hyphen_slug)
                self.assertEqual(created["template_id"], canon_id)
                self.assertEqual(created["part_count"], 18)

            # Export mode="manuscript" is an exact alias for mode="clean"
            sample_tree = seed_sample_paper(fresh_db, template_id="hole-argument")
            self.assertEqual(
                render_paper_markdown(sample_tree, mode="manuscript"),
                render_paper_markdown(sample_tree, mode="clean"),
            )
            self.assertEqual(
                render_paper_latex(sample_tree, mode="manuscript"),
                render_paper_latex(sample_tree, mode="clean"),
            )

    def test_legacy_0644_db_chmod_before_wal_and_sidecars_0600(self) -> None:
        """Existing 0644 DB (DELETE mode) is chmod'd to 0600 before WAL creation and sidecars are 0600."""
        with tempfile.TemporaryDirectory(prefix="gloss-wal-perm-") as tmpdir:
            legacy_path = Path(tmpdir) / "legacy_0644.db"
            conn = sqlite3.connect(str(legacy_path))
            try:
                conn.execute("PRAGMA journal_mode = DELETE;")
                conn.execute("CREATE TABLE t_seed (id INTEGER PRIMARY KEY);")
                conn.commit()
            finally:
                conn.close()
            os.chmod(legacy_path, 0o644)
            self.assertEqual(stat.S_IMODE(legacy_path.stat().st_mode), 0o644)

            # Open with Database(): must chmod main db to 0600 before WAL creation
            db = Database(legacy_path)
            self.assertEqual(stat.S_IMODE(legacy_path.stat().st_mode), 0o600)

            # Hold a read connection open while executing a write tx so -wal and -shm physically exist on disk
            wal_path = Path(f"{legacy_path}-wal")
            shm_path = Path(f"{legacy_path}-shm")
            with db.read_conn() as rconn:
                rconn.execute("SELECT COUNT(*) FROM papers;").fetchone()
                db.create_paper("WAL Perm Paper", init_structure=True)
                self.assertTrue(wal_path.exists(), "-wal sidecar should exist during active WAL session")
                self.assertTrue(shm_path.exists(), "-shm sidecar should exist during active WAL session")
                self.assertEqual(stat.S_IMODE(legacy_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(wal_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(shm_path.stat().st_mode), 0o600)

                # Even if an external process loosened -wal/-shm to 0644, re-initializing tightens them to 0600
                os.chmod(wal_path, 0o644)
                os.chmod(shm_path, 0o644)
                Database(legacy_path)
                self.assertEqual(stat.S_IMODE(wal_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(shm_path.stat().st_mode), 0o600)

    def test_split_part_partitions_quote_verifications_and_syncs_timestamps(self) -> None:
        paper = self.db.create_paper("Quote Split Integrity", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. Exegesis", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Quote analysis", init_children=False)

        q1 = "Diffeomorphic models represent the same physical situation."
        q2 = "Spacetime points bear their spatiotemporal metric relations essentially."
        draft_both = f'First Earman writes "{q1}" Second Maudlin argues "{q2}"'
        pt = self.db.create_part(para["id"], job="Compare Earman and Maudlin.", draft_text=draft_both)

        qv1 = {
            "quote": q1,
            "best_match": "exact",
            "matched_doc_id": "earman-norton-1987",
            "matched_doc_title": "Earman & Norton (1987)",
            "page": "518",
        }
        qv2 = {
            "quote": q2,
            "best_match": "near",
            "matched_doc_id": "maudlin-1988",
            "matched_doc_title": "Maudlin (1988)",
            "page": "86",
        }
        stale, saved = self.db.save_part_quote_verifications(
            pt["id"],
            expected_draft_text=draft_both,
            quote_verifications=[qv1, qv2],
        )
        self.assertFalse(stale)
        orig_ts = saved["quote_verified_at"]
        self.assertIsNotNone(orig_ts)
        self.assertEqual(saved["quote_checked_at"], orig_ts)

        # Case 1: Split between q1 and q2 -> each half keeps ONLY its own quote & synced timestamps
        res1 = self.db.split_part(pt["id"], sentence_index=1)
        left1, right1 = res1["left_part"], res1["right_part"]
        self.assertEqual([q["quote"] for q in left1["quote_verifications"]], [q1])
        self.assertEqual([q["quote"] for q in right1["quote_verifications"]], [q2])
        self.assertEqual(left1["quote_verified_at"], orig_ts)
        self.assertEqual(left1["quote_checked_at"], orig_ts)
        self.assertEqual(right1["quote_verified_at"], orig_ts)
        self.assertEqual(right1["quote_checked_at"], orig_ts)

        with self.db.read_conn() as conn:
            for pid in (left1["id"], right1["id"]):
                row = conn.execute(
                    "SELECT quote_verified_at, quote_checked_at FROM parts WHERE id = ?",
                    (pid,),
                ).fetchone()
                self.assertEqual(row["quote_verified_at"], orig_ts)
                self.assertEqual(row["quote_checked_at"], orig_ts)

        # Case 2: Quote only in second sentence -> left half clears verifications & timestamps, right keeps them
        draft_right_only = f'No direct quotation appears here. Only here we quote "{q1}"'
        pt_r = self.db.create_part(para["id"], job="Right quote only.", draft_text=draft_right_only)
        _, saved_r = self.db.save_part_quote_verifications(
            pt_r["id"],
            expected_draft_text=draft_right_only,
            quote_verifications=[qv1],
        )
        ts_r = saved_r["quote_verified_at"]
        res2 = self.db.split_part(pt_r["id"], sentence_index=1)
        self.assertEqual(res2["left_part"]["quote_verifications"], [])
        self.assertIsNone(res2["left_part"]["quote_verified_at"])
        self.assertIsNone(res2["left_part"]["quote_checked_at"])
        self.assertEqual([q["quote"] for q in res2["right_part"]["quote_verifications"]], [q1])
        self.assertEqual(res2["right_part"]["quote_verified_at"], ts_r)
        self.assertEqual(res2["right_part"]["quote_checked_at"], ts_r)

        # Case 3: Split right in the middle of a quote -> neither half keeps the broken quote verification
        mid_cut = res2["right_part"]["draft_text"].find("same physical")
        res3 = self.db.split_part(res2["right_part"]["id"], split_at=mid_cut)
        self.assertEqual(res3["left_part"]["quote_verifications"], [])
        self.assertIsNone(res3["left_part"]["quote_verified_at"])
        self.assertIsNone(res3["left_part"]["quote_checked_at"])
        self.assertEqual(res3["right_part"]["quote_verifications"], [])
        self.assertIsNone(res3["right_part"]["quote_verified_at"])
        self.assertIsNone(res3["right_part"]["quote_checked_at"])

    def test_merge_parts_rebinds_evaluation_runs_and_merges_filters_quote_verifications(self) -> None:
        paper = self.db.create_paper("Merge History & Quotes", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. History", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Preserve all runs", init_children=False)

        q1 = "Diffeomorphic models represent the same physical situation."
        q2 = "Spacetime points bear their spatiotemporal metric relations essentially."
        q_stale = "This quote was deleted earlier and is no longer in either draft."

        pt1 = self.db.create_part(para["id"], job="Part 1", draft_text=f'Earman writes "{q1}"')
        pt2 = self.db.create_part(
            para["id"],
            job="Part 2",
            draft_text=f'Maudlin responds "{q2}" while echoing "{q1}"',
        )

        # Seed evaluation_runs on BOTH pt1 (1 run) and pt2 (2 runs)
        e1_id, _ = self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=pt1["id"],
            graded_hash="h-pt1-1",
            draft_snapshot=pt1["draft_text"],
            job_snapshot="Part 1",
            provider="openai",
            model="gpt-4.1",
            status="yellow",
            summary="Part 1 run",
            rationale="Initial pt1 eval.",
            citations=[],
            quote_verifications=[
                {"quote": q1, "best_match": "not_found", "matched_doc_id": "earman-norton-1987", "page": ""},
                {"quote": q_stale, "best_match": "exact", "matched_doc_id": "earman-norton-1987", "page": "518"},
            ],
            trigger_source="manual",
        )
        e2_id, _ = self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=pt2["id"],
            graded_hash="h-pt2-1",
            draft_snapshot=pt2["draft_text"],
            job_snapshot="Part 2",
            provider="openai",
            model="gpt-4.1",
            status="green",
            summary="Part 2 run 1",
            rationale="First pt2 eval.",
            citations=[],
            quote_verifications=[],
            trigger_source="manual",
        )
        e3_id, pt2_after = self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=pt2["id"],
            graded_hash="h-pt2-2",
            draft_snapshot=pt2["draft_text"],
            job_snapshot="Part 2",
            provider="openai",
            model="gpt-4.1",
            status="green",
            summary="Part 2 run 2",
            rationale="Second pt2 eval.",
            citations=[],
            quote_verifications=[
                {"quote": q1, "best_match": "exact", "matched_doc_id": "earman-norton-1987", "page": "518"},
                {"quote": q2, "best_match": "exact", "matched_doc_id": "maudlin-1988", "page": "86"},
            ],
            trigger_source="manual",
        )
        pt2_ts = pt2_after["quote_verified_at"]

        merge_res = self.db.merge_parts(pt2["id"], direction="prev")
        self.assertEqual(merge_res["surviving_part_id"], pt1["id"])
        self.assertEqual(merge_res["absorbed_part_id"], pt2["id"])
        self.assertEqual(merge_res["rebound_evaluations_count"], 2)

        merged_pt = merge_res["part"]
        self.assertEqual(merged_pt["evaluation_count"], 3)
        evals = self.db.list_part_evaluations(pt1["id"])
        self.assertEqual({e["id"] for e in evals}, {e1_id, e2_id, e3_id})
        self.assertTrue(all(e["part_id"] == pt1["id"] for e in evals))

        # Quote verifications merged, deduplicated (preferring 'exact' over 'not_found'), and stale entry dropped!
        merged_qvs = merged_pt["quote_verifications"]
        self.assertEqual([q["quote"] for q in merged_qvs], [q1, q2])
        self.assertEqual(merged_qvs[0]["best_match"], "exact")
        self.assertEqual(merged_qvs[1]["best_match"], "exact")
        self.assertEqual(merged_pt["quote_verified_at"], pt2_ts)
        self.assertEqual(merged_pt["quote_checked_at"], pt2_ts)

        # Ungraded empty surviving part merged with graded absorbed part preserves absorbed accuracy + eval history
        pt_u = self.db.create_part(para["id"], job="Empty intro", draft_text="")
        pt_g = self.db.create_part(para["id"], job="Graded body", draft_text=f'See "{q2}"')
        self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=pt_g["id"],
            graded_hash="h-ptg",
            draft_snapshot=pt_g["draft_text"],
            job_snapshot="Graded body",
            provider="openai",
            model="gpt-4.1",
            status="green",
            summary="Verified body",
            rationale="Matches Maudlin.",
            citations=[],
            quote_verifications=[{"quote": q2, "best_match": "exact", "matched_doc_id": "maudlin-1988", "page": "86"}],
            trigger_source="manual",
        )
        m2 = self.db.merge_parts(pt_u["id"], direction="next")
        self.assertEqual(m2["rebound_evaluations_count"], 1)
        self.assertEqual(m2["part"]["accuracy_status"], "green")
        self.assertEqual(m2["part"]["evaluation_count"], 1)
        self.assertEqual([q["quote"] for q in m2["part"]["quote_verifications"]], [q2])

    def test_apply_parsed_outline_replace_rejects_invalid_sections_without_data_loss(self) -> None:
        paper = self.db.create_paper("Protected Paper", init_structure=True)
        sec_id = paper["sections"][0]["id"]
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
        self.db.update_part(part_id, draft_text="Important prose that must survive bad replace.")
        r_sec = self.db.create_reading(
            paper_id=paper["id"],
            scope_type="section",
            scope_id=sec_id,
            doc_id="earman-1989",
            doc_title="Earman (1989)",
            kind="pages",
            locator="p. 46",
            content_text="Keep this reading on invalid replace!",
        )

        # Sections list containing only non-dict items MUST raise ValidationError BEFORE deleting!
        for bad_tree in (
            {"sections": ["not-a-dict", 123, None]},
            {"sections": []},
        ):
            with self.assertRaises(ValidationError):
                self.db.apply_parsed_outline(paper["id"], bad_tree, strategy="replace")

        after = self.db.get_paper_tree(paper["id"])
        self.assertEqual(len(after["sections"]), 1)
        self.assertEqual(after["sections"][0]["id"], sec_id)
        self.assertEqual(
            after["sections"][0]["paragraphs"][0]["parts"][0]["draft_text"],
            "Important prose that must survive bad replace.",
        )
        self.assertEqual([r["id"] for r in self.db.list_readings(paper["id"])], [r_sec["id"]])

    def test_preexisting_wave1_sqlite_concurrent_upgrade_permissions_and_lossless_stress(self) -> None:
        """Stress-test concurrent multi-threaded upgrade of an authentic 0644 DELETE-mode Wave-1 directory."""
        with (
            tempfile.TemporaryDirectory(prefix="gloss-wave1-stress-") as tmpdir,
            MockLLMServer() as llm_srv,
        ):
            fixture = build_authentic_wave1_data_dir(
                tmpdir,
                llm_base_url=llm_srv.base_url,
                library_base_url="https://library.wave1.example.org",
            )
            w1_dir: Path = fixture["data_dir"]
            w1_db_path: Path = fixture["db_path"]
            w1_secrets_path: Path = fixture["secrets_path"]
            wal_path = Path(f"{w1_db_path}-wal")
            shm_path = Path(f"{w1_db_path}-shm")

            # Confirm pre-upgrade Wave-1 physical state (0644 files, user_version=0, DELETE mode, no WAL sidecars)
            self.assertEqual(stat.S_IMODE(w1_db_path.stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(w1_secrets_path.stat().st_mode), 0o644)
            self.assertFalse(wal_path.exists())
            self.assertFalse(shm_path.exists())

            # 1. Concurrent 12-thread Database() upgrade from user_version=0 + DELETE -> WAL
            num_threads = 12
            barrier = threading.Barrier(num_threads)
            errors: list[str] = []
            thread_results: list[tuple[int, int, int]] = []
            res_lock = threading.Lock()

            def upgrade_worker() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    db_inst = Database(w1_db_path)
                    ver = db_inst.get_schema_version()
                    papers = db_inst.list_papers()
                    t101 = db_inst.get_paper_tree(101)
                    t102 = db_inst.get_paper_tree(102)
                    evals_401 = db_inst.list_part_evaluations(401)
                    settings_map = db_inst.get_all_settings()
                    assert len(settings_map) == 6
                    with res_lock:
                        thread_results.append(
                            (
                                ver,
                                len(papers),
                                t101["part_count"] + t102["part_count"] + len(evals_401),
                            )
                        )
                except BaseException as exc:
                    with res_lock:
                        errors.append(repr(exc))

            threads = [threading.Thread(target=upgrade_worker) for _ in range(num_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertEqual(errors, [], f"Concurrent Wave-1 upgrade hit errors: {errors}")
            self.assertEqual(len(thread_results), num_threads)
            self.assertTrue(all(r == (SCHEMA_VERSION, 2, 9) for r in thread_results))

            # 2. Boot full AppContext(seed_if_empty=True): must NOT insert a duplicate sample paper
            app = AppContext(
                data_dir=w1_dir,
                enable_scheduler=False,
                seed_if_empty=True,
            )
            try:
                self.assertEqual(app.db.count_papers(), 2)

                # Hold an active read cursor + no-op write so -wal and -shm sidecars are live on disk
                with app.db.read_conn() as rconn:
                    jmode = str(rconn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
                    self.assertEqual(jmode, "wal")
                    self.assertEqual(
                        str(rconn.execute("PRAGMA integrity_check;").fetchone()[0]).lower(),
                        "ok",
                    )
                    self.assertEqual(rconn.execute("PRAGMA foreign_key_check;").fetchall(), [])
                    app.db.set_settings({"example_slot": "frontier"})

                    self.assertTrue(wal_path.exists())
                    self.assertTrue(shm_path.exists())
                    self.assertEqual(stat.S_IMODE(w1_dir.stat().st_mode), 0o700)
                    self.assertEqual(stat.S_IMODE(w1_db_path.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(wal_path.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(shm_path.stat().st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(w1_secrets_path.stat().st_mode), 0o600)

                # 3. Verify zero data loss across settings, secrets, OAuth session, papers, readings, and evaluations
                pub = app.config.get_public_settings()
                self.assertEqual(pub["frontier"]["provider"], "openai")
                self.assertEqual(pub["frontier"]["model"], "gpt-4.1")
                self.assertEqual(pub["fast"]["provider"], "anthropic")
                self.assertEqual(pub["fast"]["model"], "claude-3-5-haiku-latest")
                self.assertEqual(pub["example_slot"], "frontier")
                self.assertEqual(pub["library_url"], fixture["norm_library_url"])
                self.assertFalse(pub["scheduler_enabled"])
                self.assertEqual(pub["scheduler_interval_seconds"], 1800)
                self.assertTrue(pub["library_has_password"])
                self.assertTrue(pub["library_connected"])
                for prov in ("gemini", "anthropic", "openai"):
                    self.assertTrue(pub["providers"][prov]["has_key"])
                    self.assertNotIn(fixture["api_keys"][prov], json.dumps(pub))
                creds = app.config.get_library_credentials()
                self.assertEqual(creds["oauth_session"]["access_token"], fixture["oauth_access_token"])
                self.assertEqual(creds["oauth_session"]["refresh_token"], fixture["oauth_refresh_token"])

                tree101 = app.db.get_paper_tree(101)
                self.assertEqual(tree101["template_id"], "")
                self.assertEqual(tree101["part_count"], 4)
                self.assertEqual(tree101["drafted_part_count"], 3)
                self.assertEqual(tree101["over_budget_part_count"], 1)
                self.assertEqual(
                    tree101["accuracy_counts"],
                    {"green": 1, "yellow": 1, "red": 1, "ungraded": 1},
                )
                self.assertEqual(len(tree101["readings"]), 5)
                self.assertEqual(
                    {r["scope_type"] for r in tree101["readings"]},
                    {"paper", "section", "paragraph", "part"},
                )
                self.assertEqual(
                    {r["kind"] for r in tree101["readings"]},
                    {"pages", "concordance", "search"},
                )

                para301 = tree101["sections"][0]["paragraphs"][0]
                rollup301 = para301["job_rollup"]
                self.assertEqual(rollup301["rollup_state"], "partial")
                self.assertEqual(rollup301["total_parts"], 4)
                self.assertEqual(rollup301["drafted_parts"], 3)
                self.assertEqual(rollup301["satisfied_parts"], 1)
                self.assertEqual(rollup301["partial_parts"], 1)
                self.assertEqual(rollup301["not_started_parts"], 1)
                self.assertEqual(rollup301["uncoached_parts"], 1)
                self.assertEqual(rollup301["over_budget_parts"], 1)
                self.assertIn(
                    "Trim from 4 sentences down to 3 sentences.",
                    rollup301["remaining_gaps"],
                )

                parts301 = {pt["id"]: pt for pt in para301["parts"]}
                self.assertEqual(
                    [parts301[pid]["evaluation_count"] for pid in (401, 402, 403, 404)],
                    [3, 2, 1, 0],
                )
                self.assertEqual(
                    [parts301[pid]["coach_seq"] for pid in (401, 402, 403, 404)],
                    [4, 7, 2, 1],
                )
                # Wave-1 parts with non-empty quote_verifications backfilled quote_verified_at & quote_checked_at
                for pid_with_qv in (401, 402, 403):
                    self.assertIsNotNone(parts301[pid_with_qv]["quote_verified_at"])
                    self.assertEqual(
                        parts301[pid_with_qv]["quote_checked_at"],
                        parts301[pid_with_qv]["quote_verified_at"],
                    )
                self.assertIsNone(parts301[404]["quote_verified_at"])
                self.assertIsNone(parts301[404]["quote_checked_at"])

                # Cascade order preserved across all 4 scopes
                cascaded_401 = app.db.list_readings(101, part_id=401)
                self.assertEqual([r["id"] for r in cascaded_401], [501, 502, 503, 504])
                eval_ids_401 = [e["id"] for e in app.db.list_part_evaluations(401)]
                self.assertEqual(eval_ids_401, [603, 602, 601])

                # 4. Byte-identical Wave-1 grade-hash deduplication -> ZERO LLM calls on accuracy sweep!
                for pid_graded in (401, 402, 403):
                    pt = parts301[pid_graded]
                    self.assertEqual(pt["last_graded_hash"], fixture["hashes"][pid_graded])
                    self.assertEqual(pt["current_grade_hash"], fixture["hashes"][pid_graded])
                    self.assertFalse(pt["accuracy_stale"])

                tree102 = app.db.get_paper_tree(102)
                pt405 = tree102["sections"][0]["paragraphs"][0]["parts"][0]
                self.assertEqual(pt405["current_grade_hash"], fixture["hashes"][405])
                self.assertFalse(pt405["accuracy_stale"])
                self.assertEqual(pt405["evaluation_count"], 2)
                self.assertEqual(tree102["sections"][0]["paragraphs"][0]["job_rollup"]["satisfied_parts"], 1)

                sweep101 = app.accuracy.sweep_paper(101, force=False)
                self.assertEqual(sweep101["evaluated_count"], 0)
                self.assertEqual(sweep101["skipped_unchanged_count"], 3)
                self.assertEqual(sweep101["skipped_empty_count"], 1)
                self.assertEqual(len(llm_srv.requests), 0)
            finally:
                app.close()

    def test_adversarial_outline_roman_alpha_mixed_markdown_prose_and_export_footnotes(self) -> None:
        # 1. I. / A. / B. / C. / D. indented AND unindented (including H. -> I. continuation)
        indented_abcd = (
            "Title: Spacetime Modal Profiles\n"
            "I. The Hole Argument\n"
            "  A. Define bare manifold M\n"
            "    - Identify spacetime points primitive haecceities.\n"
            "  B. Construct hole diffeomorphism d\n"
            "    - Restrict d to open region H.\n"
            "  C. State Leibniz Equivalence\n"
            "    - Diffeomorphic models represent one world.\n"
            "  D. Derive physical indeterminism\n"
            "    - Underdetermination follows inside H.\n"
            "II. Structuralist Resolution\n"
            "  A. Replace haecceities with structural roles\n"
            "    - Individuate points via metric relations.\n"
        )
        t_abcd = parse_raw_outline_deterministic(indented_abcd)
        self.assertEqual(len(t_abcd["sections"]), 2)
        self.assertEqual(t_abcd["sections"][0]["title"], "I. The Hole Argument")
        self.assertEqual(len(t_abcd["sections"][0]["paragraphs"]), 4)
        self.assertEqual(
            [p["job"] for p in t_abcd["sections"][0]["paragraphs"]],
            [
                "Define bare manifold M",
                "Construct hole diffeomorphism d",
                "State Leibniz Equivalence",
                "Derive physical indeterminism",
            ],
        )
        self.assertEqual(t_abcd["sections"][1]["title"], "II. Structuralist Resolution")

        unindented_a_to_i = (
            "I. Nine Objections\n"
            "A. First objection\n"
            "B. Second objection\n"
            "C. Third objection\n"
            "D. Fourth objection\n"
            "E. Fifth objection\n"
            "F. Sixth objection\n"
            "G. Seventh objection\n"
            "H. Eighth objection\n"
            "I. Ninth objection\n"
            "II. Replies\n"
            "A. Unified reply\n"
        )
        t_nine = parse_raw_outline_deterministic(unindented_a_to_i)
        self.assertEqual(len(t_nine["sections"]), 2)
        self.assertEqual(len(t_nine["sections"][0]["paragraphs"]), 9)
        self.assertEqual(t_nine["sections"][0]["paragraphs"][2]["job"], "Third objection")
        self.assertEqual(t_nine["sections"][0]["paragraphs"][3]["job"], "Fourth objection")
        self.assertEqual(t_nine["sections"][0]["paragraphs"][8]["job"], "Ninth objection")

        # 2. Scholar-initial prose lines must preserve initials without splitting into alpha/Roman headings
        scholar_prose = (
            "I. Historical Lineage\n"
            "W. V. O. Quine (1948) critiques bloated modal commitments. "
            "J. Earman (1989) sistematizes spacetime symmetries.\n"
            "D. Lewis (1986, p. 2) defends genuine modal realism. "
            "I. Newton (1687) introduces the rotating bucket.\n"
        )
        t_scholar = parse_raw_outline_deterministic(scholar_prose)
        self.assertEqual(len(t_scholar["sections"]), 1)
        all_jobs = [
            pt["job"]
            for para in t_scholar["sections"][0]["paragraphs"]
            for pt in para["parts"]
        ]
        self.assertTrue(any(j.startswith("W. V. O. Quine (1948)") for j in all_jobs))
        self.assertTrue(any(j.startswith("J. Earman (1989)") for j in all_jobs))
        self.assertTrue(any(j.startswith("D. Lewis (1986, p. 2)") for j in all_jobs))
        self.assertTrue(any(j.startswith("I. Newton (1687)") for j in all_jobs))

        # 3. Mixed Markdown ## / ### headings + plain prose blocks + bullets
        mixed_md_prose = (
            "# Relativity and Presentism\n"
            "Thesis: Frame-dependent simultaneity refutes presentism.\n\n"
            "## 1. Einstein Synchrony\n"
            "Job: Establish foliation dependence.\n\n"
            "### Paragraph 1: Operational Definition\n"
            "Inertial observers synchronize clocks by symmetric light signals (cf. Einstein 1905, sec. 1). "
            "Spacelike-separated events reverse temporal order across boosted frames.\n\n"
            "### Paragraph 2: Putnam's Argument\n"
            "- State transitivity of co-reality across inertial observers.\n"
            "- Deduce four-dimensional eternalism.\n"
        )
        t_mixed = parse_raw_outline_deterministic(mixed_md_prose)
        self.assertEqual(t_mixed["title"], "Relativity and Presentism")
        self.assertEqual(len(t_mixed["sections"]), 1)
        sec_m = t_mixed["sections"][0]
        self.assertEqual(sec_m["job"], "Establish foliation dependence.")
        self.assertEqual(len(sec_m["paragraphs"]), 2)
        p1_jobs = [pt["job"] for pt in sec_m["paragraphs"][0]["parts"]]
        self.assertEqual(len(p1_jobs), 2)
        self.assertIn("Einstein 1905, sec. 1", p1_jobs[0])
        self.assertIn("Spacelike-separated events", p1_jobs[1])
        self.assertEqual(len(sec_m["paragraphs"][1]["parts"]), 2)

        # 4. Roman section prefix stripping for LaTeX without touching normal English words
        self.assertEqual(strip_leading_section_number("I. The Hole Argument"), "The Hole Argument")
        self.assertEqual(strip_leading_section_number("Section IV: Objections"), "Objections")
        self.assertEqual(
            strip_leading_section_number("In Defense of Presentism"),
            "In Defense of Presentism",
        )
        self.assertEqual(strip_leading_section_number("Vague Boundaries"), "Vague Boundaries")

        # 5. Empty/jobless sections & paragraphs + stale-quote suppression in exports
        paper = self.db.create_paper("Adversarial Footnote Paper", init_structure=False)
        empty_sec = self.db.create_section(
            paper["id"],
            "I. Empty Jobless Section",
            job="",
            init_children=False,
        )
        para_empty_sec = self.db.create_section(
            paper["id"],
            "II. Jobless Paragraph Section",
            job="",
            init_children=False,
        )
        empty_para = self.db.create_paragraph(
            para_empty_sec["id"],
            job="",
            init_children=False,
        )
        active_sec = self.db.create_section(
            paper["id"],
            "III. Stale Quote Section",
            job="Test stale quote filtering.",
            init_children=False,
        )
        active_para = self.db.create_paragraph(
            active_sec["id"],
            job="Edit quote out of draft.",
            init_children=False,
        )
        q_orig = "Diffeomorphic models represent the same physical situation."
        pt = self.db.create_part(
            active_para["id"],
            job="Quote then paraphrase.",
            draft_text=f'Earman writes "{q_orig}"',
        )
        self.db.record_accuracy_evaluation(
            paper_id=paper["id"],
            part_id=pt["id"],
            graded_hash="h-stale-fn",
            draft_snapshot=pt["draft_text"],
            job_snapshot=pt["job"],
            provider="openai",
            model="gpt-4.1",
            status="green",
            summary="Verified quote.",
            rationale="Exact match on p. 518.",
            citations=[],
            quote_verifications=[
                {
                    "quote": q_orig,
                    "best_match": "exact",
                    "matched_doc_id": "earman-norton-1987",
                    "matched_doc_title": "Earman & Norton (1987)",
                    "page": "518",
                }
            ],
            trigger_source="manual",
        )
        # Edit pt to a non-empty paraphrase that NO LONGER contains q_orig!
        self.db.update_part(
            pt["id"],
            draft_text="Earman paraphrases general covariance without any direct quotation.",
        )

        # Attach scoped readings to empty_sec and empty_para
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="section",
            scope_id=empty_sec["id"],
            doc_id="stein-1967",
            doc_title="Stein (1967)",
            kind="pages",
            locator="p. 175",
            content_text="Empty section reading.",
        )
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="paragraph",
            scope_id=empty_para["id"],
            doc_id="maudlin-1988",
            doc_title="Maudlin (1988)",
            kind="pages",
            locator="p. 86",
            content_text="Empty paragraph reading.",
        )

        tree = self.db.get_paper_tree(paper["id"])

        # Clean & annotated exports MUST NOT emit phantom stale verified-quote footnotes for Earman & Norton p. 518
        clean_md = render_paper_markdown(tree, mode="clean", include_footnotes=True)
        clean_tex = render_paper_latex(tree, mode="clean", include_footnotes=True)
        self.assertNotIn("verified exact quote", clean_md)
        self.assertNotIn("Earman & Norton", clean_md)
        self.assertNotIn("verified exact quote", clean_tex)

        ann_md = render_paper_markdown(tree, mode="annotated", include_footnotes=True)
        ann_tex = render_paper_latex(tree, mode="annotated", include_footnotes=True)
        self.assertNotIn("verified exact quote", ann_md)
        self.assertNotIn("verified exact quote", ann_tex)

        # Every [^n]: definition in annotated Markdown MUST be referenced in the body (zero orphaned footnotes!)
        body_md, _, defs_md = ann_md.partition("\n---\n")
        def_nums = re.findall(r"^\[\^(\d+)\]:", defs_md, flags=re.MULTILINE)
        self.assertEqual(len(def_nums), 2)
        for num in def_nums:
            self.assertIn(f"[^{num}]", body_md, f"Orphaned Markdown footnote [^{num}] in:\n{ann_md}")

        # Both empty-section and empty-paragraph footnotes MUST appear in annotated LaTeX (zero dropped footnotes!)
        self.assertIn(r"\section{Empty Jobless Section}", ann_tex)
        self.assertIn(r"\footnote{Stein (1967), p. 175}", ann_tex)
        self.assertIn(r"\footnote{Maudlin (1988), p. 86}", ann_tex)

    def test_raw_outline_classifier_hierarchy_and_mixed_prose_edge_cases(self) -> None:
        # 1. Direct _classify_messy_line assertions: indented single letters & standalone C/D/L/M -> alpha_upper
        for line, expected_kind in (
            ("  C. Third paragraph move", "alpha_upper"),
            ("  D. Fourth paragraph move", "alpha_upper"),
            ("  L. Twelfth paragraph move", "alpha_upper"),
            ("  M. Thirteenth paragraph move", "alpha_upper"),
            ("  I. Indented ninth move", "alpha_upper"),
            ("  V. Indented twenty-second move", "alpha_upper"),
            ("  X. Indented twenty-fourth move", "alpha_upper"),
            ("C. Standalone alpha paragraph", "alpha_upper"),
            ("D. Standalone alpha paragraph", "alpha_upper"),
            ("L. Standalone alpha paragraph", "alpha_upper"),
            ("M. Standalone alpha paragraph", "alpha_upper"),
            ("I. Top-level Roman section", "roman_upper"),
            ("II. Second Roman section", "roman_upper"),
            ("IV. Fourth Roman section", "roman_upper"),
            ("I.E. no-space initialism prose.", "prose"),
            ("V.1 technical notation prose.", "prose"),
            ("J. Earman & J. Norton (1987) frame the hole argument.", "prose"),
            ("D. Lewis's (1986) counterpart theory rejects haecceitism.", "prose"),
        ):
            with self.subTest(line=line):
                _, kind, _, _ = _classify_messy_line(line)
                self.assertEqual(kind, expected_kind)

        # 2. H2 followed by indent-0 Roman I. must NOT raise IndexError on empty H2 label
        h2_then_roman = "## Background\nI. Main Argument\n  - First step.\n"
        t_h2_rom = parse_raw_outline_deterministic(h2_then_roman)
        self.assertEqual(len(t_h2_rom["sections"]), 2)
        self.assertEqual(t_h2_rom["sections"][1]["title"], "I. Main Argument")

        # 3. Unindented A..H (with child bullets!) -> I. stays alpha_upper inside Section I (not bogus section)
        bulleted_a_to_i = (
            "I. Nine Objections\n"
            "A. First objection\n"
            "  - Detail A.\n"
            "B. Second objection\n"
            "C. Third objection\n"
            "D. Fourth objection\n"
            "E. Fifth objection\n"
            "F. Sixth objection\n"
            "G. Seventh objection\n"
            "H. Eighth objection\n"
            "  - Detail H.\n"
            "I. Ninth objection\n"
            "  - Detail I.\n"
            "II. Unified Replies\n"
            "  - Reply step.\n"
        )
        t_bi = parse_raw_outline_deterministic(bulleted_a_to_i)
        self.assertEqual(len(t_bi["sections"]), 2)
        self.assertEqual(len(t_bi["sections"][0]["paragraphs"]), 9)
        self.assertEqual(t_bi["sections"][0]["paragraphs"][8]["job"], "Ninth objection")
        self.assertEqual(t_bi["sections"][0]["paragraphs"][8]["parts"][0]["job"], "Detail I.")
        self.assertEqual(t_bi["sections"][1]["title"], "II. Unified Replies")

        # 4. Uniformly indented pasted I./A./B./C./D./II. outline dedents cleanly
        pasted_indented = (
            "  I. Setup\n"
            "    A. Alpha\n"
            "      - Step 1.\n"
            "    B. Beta\n"
            "    C. Gamma\n"
            "    D. Delta\n"
            "  II. Payoff\n"
            "    A. Conclusion\n"
        )
        t_dedent = parse_raw_outline_deterministic(pasted_indented)
        self.assertEqual([s["title"] for s in t_dedent["sections"]], ["I. Setup", "II. Payoff"])
        self.assertEqual([p["job"] for p in t_dedent["sections"][0]["paragraphs"]], ["Alpha", "Beta", "Gamma", "Delta"])

        # 5. H1 + introductory prose before H2 + H2 prose + H3 prose + H3 bullets -> ZERO prose dropped!
        rich_mixed = (
            "# Spacetime Modalities\n"
            "Author: T. Maudlin\n"
            "Thesis: Metric relations individuate points.\n"
            "Introductory prose before section one. Second introductory sentence.\n\n"
            "## 1. Direct H2 Prose\n"
            "Section prose sentence one (cf. Earman 1989, p. 46). Section prose sentence two.\n\n"
            "## 2. Mixed H3 Prose and Bullets\n"
            "### Paragraph 1: Prose Move\n"
            "First paragraph prose sentence. Second paragraph prose sentence.\n\n"
            "### Paragraph 2: Bullet Move\n"
            "- Explicit bullet one.\n"
            "  Example: Sample prose.\n"
            "  Draft: Drafted prose.\n"
            "- Explicit bullet two.\n"
        )
        t_rich = parse_raw_outline_deterministic(rich_mixed)
        self.assertEqual(t_rich["title"], "Spacetime Modalities")
        self.assertEqual(t_rich["author"], "T. Maudlin")
        self.assertEqual(t_rich["thesis"], "Metric relations individuate points.")
        self.assertEqual(len(t_rich["sections"]), 3)
        self.assertEqual(
            [pt["job"] for pt in t_rich["sections"][0]["paragraphs"][0]["parts"]],
            ["Introductory prose before section one.", "Second introductory sentence."],
        )
        self.assertEqual(
            [pt["job"] for pt in t_rich["sections"][1]["paragraphs"][0]["parts"]],
            ["Section prose sentence one (cf. Earman 1989, p. 46).", "Section prose sentence two."],
        )
        self.assertEqual(
            [pt["job"] for pt in t_rich["sections"][2]["paragraphs"][0]["parts"]],
            ["First paragraph prose sentence.", "Second paragraph prose sentence."],
        )
        b_parts = t_rich["sections"][2]["paragraphs"][1]["parts"]
        self.assertEqual([pt["job"] for pt in b_parts], ["Explicit bullet one.", "Explicit bullet two."])
        self.assertEqual(b_parts[0]["example_text"], "Sample prose.")
        self.assertEqual(b_parts[0]["draft_text"], "Drafted prose.")

        # 6. Title: prefix + H2 + bullet strips 'Title:' cleanly; H3-only outline keeps 1 section with 2 paragraphs
        t_title_md = parse_raw_outline_deterministic("Title: Clean Title\n## 1. Sec\n- Item.\n")
        self.assertEqual(t_title_md["title"], "Clean Title")

        t_h3_only = parse_raw_outline_deterministic(
            "### Paragraph 1: Setup\nFirst sentence. Second sentence.\n\n### Paragraph 2: Payoff\n- Bullet.\n",
            fallback_title="H3 Outline",
        )
        self.assertEqual(len(t_h3_only["sections"]), 1)
        self.assertEqual(len(t_h3_only["sections"][0]["paragraphs"]), 2)
        self.assertEqual(
            [pt["job"] for pt in t_h3_only["sections"][0]["paragraphs"][0]["parts"]],
            ["First sentence.", "Second sentence."],
        )

    def test_export_footnote_quote_filtering_parity_and_annotated_empty_scopes(self) -> None:
        q_exact = "Diffeomorphic models represent the same physical situation."
        q_other = "Spacetime points bear their spatiotemporal metric relations essentially."

        # Construct a raw tree exercising:
        # - Part 1: unquoted paraphrase containing exact words of q_exact WITHOUT quotation marks -> NO phantom footnote!
        # - Part 2: edited quote inside quotes (no longer matches q_exact) -> NO phantom footnote!
        # - Part 3: curly-quoted + multiline q_other alongside stale q_exact -> emits ONLY q_other!
        # - Part 4: literal "[^1]" in prose while a paper-scoped reading exists -> paper reading still emitted!
        # - Empty jobless section with section reading + jobless section with empty jobless para carrying sec & para readings
        raw_tree = {
            "id": 99,
            "title": "Footnote Precision & Empty Scopes",
            "author": "A. Author",
            "thesis": "Exact quote filtering prevents phantom footnotes.",
            "readings": [
                {
                    "id": 1,
                    "scope_type": "paper",
                    "scope_id": 99,
                    "doc_id": "earman-1989",
                    "doc_title": "Earman (1989)",
                    "kind": "pages",
                    "locator": "p. 46",
                },
                {
                    "id": 2,
                    "scope_type": "section",
                    "scope_id": 201,
                    "doc_id": "stein-1967",
                    "doc_title": "Stein (1967)",
                    "kind": "pages",
                    "locator": "p. 175",
                },
                {
                    "id": 3,
                    "scope_type": "section",
                    "scope_id": 202,
                    "doc_id": "norton-2019",
                    "doc_title": "Norton (2019)",
                    "kind": "pages",
                    "locator": "pp. 12-14",
                },
                {
                    "id": 4,
                    "scope_type": "paragraph",
                    "scope_id": 302,
                    "doc_id": "putnam-1967",
                    "doc_title": "Putnam (1967)",
                    "kind": "pages",
                    "locator": "p. 242",
                },
            ],
            "sections": [
                {
                    "id": 200,
                    "title": "I. Quote Filtering Cases",
                    "job": "Verify intact direct quotes only.",
                    "paragraphs": [
                        {
                            "id": 300,
                            "job": "Test unquoted, edited, and curly-quoted parts.",
                            "parts": [
                                {
                                    "id": 401,
                                    "job": "Unquoted paraphrase",
                                    "draft_text": f"Earman holds that {q_exact}",
                                    "sentence_count": 1,
                                    "accuracy_status": "green",
                                    "accuracy_summary": "",
                                    "accuracy_citations": [],
                                    "quote_verifications": [
                                        {
                                            "quote": q_exact,
                                            "best_match": "exact",
                                            "matched_doc_id": "earman-norton-1987",
                                            "matched_doc_title": "Earman & Norton (1987)",
                                            "page": "518",
                                        }
                                    ],
                                },
                                {
                                    "id": 402,
                                    "job": "Edited direct quote",
                                    "draft_text": 'Earman writes "Diffeomorphic models represent the same physical situation in vacuum."',
                                    "sentence_count": 1,
                                    "accuracy_status": "green",
                                    "accuracy_summary": "",
                                    "accuracy_citations": [],
                                    "quote_verifications": [
                                        {
                                            "quote": q_exact,
                                            "best_match": "exact",
                                            "matched_doc_id": "earman-norton-1987",
                                            "matched_doc_title": "Earman & Norton (1987)",
                                            "page": "518",
                                        }
                                    ],
                                },
                                {
                                    "id": 403,
                                    "job": "Curly-quoted intact quote alongside stale split quote",
                                    "draft_text": (
                                        "Maudlin insists \u201cSpacetime points bear their\n"
                                        "spatiotemporal   metric relations essentially.\u201d"
                                    ),
                                    "sentence_count": 1,
                                    "accuracy_status": "green",
                                    "accuracy_summary": "",
                                    "accuracy_citations": [],
                                    "quote_verifications": [
                                        {
                                            "quote": q_exact,
                                            "best_match": "exact",
                                            "matched_doc_id": "earman-norton-1987",
                                            "matched_doc_title": "Earman & Norton (1987)",
                                            "page": "518",
                                        },
                                        {
                                            "quote": q_other,
                                            "best_match": "near",
                                            "matched_doc_id": "maudlin-1988",
                                            "matched_doc_title": "Maudlin (1988)",
                                            "page": "86",
                                        },
                                    ],
                                },
                                {
                                    "id": 404,
                                    "job": "Literal markdown footnote marker in prose",
                                    "draft_text": "Note how raw Markdown writes [^1] and [^5] inline.",
                                    "sentence_count": 1,
                                    "accuracy_status": "ungraded",
                                    "accuracy_summary": "",
                                    "accuracy_citations": [],
                                    "quote_verifications": [],
                                },
                            ],
                        }
                    ],
                },
                {
                    "id": 201,
                    "title": "II. Empty Jobless Section",
                    "job": "",
                    "paragraphs": [],
                },
                {
                    "id": 202,
                    "title": "III. Jobless Section With Empty Jobless Paragraph",
                    "job": "",
                    "paragraphs": [
                        {
                            "id": 302,
                            "job": "",
                            "parts": [],
                        }
                    ],
                },
            ],
        }

        ann_md = render_paper_markdown(raw_tree, mode="annotated", include_footnotes=True)
        ann_tex = render_paper_latex(raw_tree, mode="annotated", include_footnotes=True)
        clean_md = render_paper_markdown(raw_tree, mode="clean", include_footnotes=True)
        clean_tex = render_paper_latex(raw_tree, mode="clean", include_footnotes=True)

        # Stale/unquoted/edited Earman & Norton p. 518 must NEVER appear in any export
        for out in (ann_md, ann_tex, clean_md, clean_tex):
            self.assertNotIn("Earman & Norton", out)
            self.assertNotIn(r"Earman \& Norton", out)
            self.assertNotIn("verified exact quote", out)

        # Curly-quoted intact Maudlin near-match MUST appear in all exports
        self.assertIn("Maudlin (1988), p. 86 (verified near-match quote)", ann_md)
        self.assertIn("Maudlin (1988), p. 86 (verified near-match quote)", clean_md)
        self.assertIn(r"\footnote{Maudlin (1988), p. 86 (verified near-match quote)}", ann_tex)
        self.assertIn(r"\footnote{Maudlin (1988), p. 86 (verified near-match quote)}", clean_tex)

        # Annotated Markdown: all 5 footnotes defined AND referenced in body (including Paper Readings despite literal [^5] in prose!)
        body_md, _, defs_md = ann_md.partition("\n---\n")
        def_nums = re.findall(r"^\[\^(\d+)\]:", defs_md, flags=re.MULTILINE)
        self.assertEqual(def_nums, ["1", "2", "3", "4", "5"])
        self.assertIn("> **Section Readings:** [^2]", body_md)
        self.assertIn("> **Scoped Readings:** [^3][^4]", body_md)
        self.assertIn("**Paper Readings:** [^5]", body_md)
        for num in def_nums:
            self.assertIn(f"[^{num}]", body_md)

        # Annotated LaTeX: zero dropped footnotes across empty section, empty paragraph, and paper scope
        self.assertIn(r"\footnote{Stein (1967), p. 175}", ann_tex)
        self.assertIn(r"\footnote{Norton (2019), pp. 12-14}", ann_tex)
        self.assertIn(r"\footnote{Putnam (1967), p. 242}", ann_tex)
        self.assertIn(r"\footnote{Earman (1989), p. 46}", ann_tex)
        self.assertIsNone(re.search(r"(?<!\\)[%&$#_]", ann_tex))

    def test_idempotent_quote_timestamp_backfill_on_v3_and_short_quote_split_merge_and_scholar_prose(
        self,
    ) -> None:
        # 1. Already-v3 DB with NULL quote_verified_at/quote_checked_at, non-NULL accuracy_checked_at,
        #    and non-empty quote_verifications idempotently backfills on reopen (leaving '[]' NULL).
        with tempfile.TemporaryDirectory(prefix="gloss-v3-backfill-") as tmpdir:
            v3_path = Path(tmpdir) / "v3_backfill.db"
            db1 = Database(v3_path)
            paper = db1.create_paper("Backfill Paper", init_structure=False)
            sec = db1.create_section(paper["id"], "1. Sec", init_children=False)
            para = db1.create_paragraph(sec["id"], job="Para", init_children=False)
            pt_with_qv = db1.create_part(para["id"], job="Has quote", draft_text='See "bare manifold".')
            pt_empty_qv = db1.create_part(para["id"], job="No quote", draft_text="Plain paraphrase.")
            acc_ts = "2026-01-15T10:00:00.000+00:00"
            with db1.write_tx() as wconn:
                wconn.execute(
                    """
                    UPDATE parts
                    SET quote_verifications = ?,
                        quote_verified_at = NULL,
                        quote_checked_at = NULL,
                        accuracy_checked_at = ?
                    WHERE id = ?
                    """,
                    (
                        json.dumps([{"quote": "bare manifold", "best_match": "exact", "page": "518"}]),
                        acc_ts,
                        pt_with_qv["id"],
                    ),
                )
                wconn.execute(
                    """
                    UPDATE parts
                    SET quote_verifications = '[]',
                        quote_verified_at = NULL,
                        quote_checked_at = NULL,
                        accuracy_checked_at = ?
                    WHERE id = ?
                    """,
                    (acc_ts, pt_empty_qv["id"]),
                )
            self.assertEqual(db1.get_schema_version(), SCHEMA_VERSION)

            # Reopen -> idempotent backfill populates pt_with_qv and keeps pt_empty_qv NULL
            db2 = Database(v3_path)
            p_filled = db2.get_part(pt_with_qv["id"])
            p_empty = db2.get_part(pt_empty_qv["id"])
            self.assertEqual(p_filled["quote_verified_at"], acc_ts)
            self.assertEqual(p_filled["quote_checked_at"], acc_ts)
            self.assertIsNone(p_empty["quote_verified_at"])
            self.assertIsNone(p_empty["quote_checked_at"])

            # 2. Short (<20 char) direct quotes survive split_part() and merge_parts() with tie-breaking dedup
            short_q = "bare manifold"
            pt_short = db2.create_part(
                para["id"],
                job="Short quote part",
                draft_text=f'Earman critiques "{short_q}". Maudlin agrees.',
            )
            db2.save_part_quote_verifications(
                pt_short["id"],
                expected_draft_text=pt_short["draft_text"],
                quote_verifications=[{"quote": short_q, "best_match": "exact", "page": ""}],
            )
            sp = db2.split_part(pt_short["id"], sentence_index=1)
            self.assertEqual([q["quote"] for q in sp["left_part"]["quote_verifications"]], [short_q])
            self.assertIsNotNone(sp["left_part"]["quote_verified_at"])
            self.assertEqual(sp["right_part"]["quote_verifications"], [])
            self.assertIsNone(sp["right_part"]["quote_verified_at"])

            # Give right half the same quote WITH a page locator and merge -> prefers entry with page!
            db2.update_part(sp["right_part"]["id"], draft_text=f'Maudlin also rejects "{short_q}".')
            db2.save_part_quote_verifications(
                sp["right_part"]["id"],
                expected_draft_text=f'Maudlin also rejects "{short_q}".',
                quote_verifications=[{"quote": short_q, "best_match": "exact", "page": "86"}],
            )
            mg = db2.merge_parts(sp["left_part"]["id"], direction="next")
            self.assertEqual(len(mg["part"]["quote_verifications"]), 1)
            self.assertEqual(mg["part"]["quote_verifications"][0]["page"], "86")

            # Verify non-empty update_part() does NOT clear existing quote_verifications
            edited = db2.update_part(mg["part"]["id"], draft_text="Non-empty edited prose without quotes.")
            self.assertEqual(len(edited["quote_verifications"]), 1)

        # 3. Multi-sentence indent-0 scholar-initial prose (without year citations) + rich author patterns
        for prose_line in (
            "W. V. O. Quine critiques bloated modal commitments.",
            "J. Earman (1989) frames the hole argument.",
            "D. Lewis (1986) defends modal realism.",
            "J. Earman rejects bare manifold substantivalism. He endorses Leibniz Equivalence.",
            "D. Lewis defends counterpart theory. Bare haecceitism collapses.",
            "I. Newton describes the rotating bucket in the Scholium. Water becomes concave.",
            "V. Fock analyzed harmonic coordinates. His account challenged general covariance.",
            "J. Earman et al. (1987) reject bare points.",
            "N. Kemp Smith (1929) translates Kant's Critique.",
            "B. van Fraassen (1980) defends constructive empiricism.",
            "A. Einstein, B. Podolsky, and N. Rosen (1935) formulate EPR.",
            "I. Newton (1687/1999) introduces the bucket.",
        ):
            with self.subTest(prose_line=prose_line):
                _, kind, _, txt = _classify_messy_line(prose_line)
                self.assertEqual(kind, "prose")
                self.assertEqual(txt, prose_line)

        pure_scholar_notes = (
            "J. Earman rejects bare manifold substantivalism. He endorses Leibniz Equivalence.\n\n"
            "I. Newton introduces the rotating bucket. Water climbs the bucket walls.\n"
        )
        parsed_notes = parse_raw_outline_deterministic(pure_scholar_notes, fallback_title="Scholar Notes")
        self.assertEqual(len(parsed_notes["sections"]), 1)
        self.assertEqual(len(parsed_notes["sections"][0]["paragraphs"]), 2)
        self.assertEqual(
            [pt["job"] for pt in parsed_notes["sections"][0]["paragraphs"][0]["parts"]],
            [
                "J. Earman rejects bare manifold substantivalism.",
                "He endorses Leibniz Equivalence.",
            ],
        )
        self.assertEqual(
            [pt["job"] for pt in parsed_notes["sections"][0]["paragraphs"][1]["parts"]],
            [
                "I. Newton introduces the rotating bucket.",
                "Water climbs the bucket walls.",
            ],
        )

        # 4. Numbered sections with indented C./D./I./V./X. paragraphs stay nested under enclosing section
        num_sec_outline = (
            "1. Core Debate\n"
            "  A. Alpha move\n"
            "    - Detail A.\n"
            "  B. Beta move\n"
            "  C. Gamma move\n"
            "  D. Delta move\n"
            "  I. Iota move\n"
            "  V. Vee move\n"
            "  X. Ex move\n"
            "2. Closing Reply\n"
            "  A. Final point\n"
        )
        t_num = parse_raw_outline_deterministic(num_sec_outline)
        self.assertEqual([s["title"] for s in t_num["sections"]], ["1. Core Debate", "2. Closing Reply"])
        self.assertEqual(
            [p["job"] for p in t_num["sections"][0]["paragraphs"]],
            ["Alpha move", "Beta move", "Gamma move", "Delta move", "Iota move", "Vee move", "Ex move"],
        )
        self.assertEqual([p["job"] for p in t_num["sections"][1]["paragraphs"]], ["Final point"])

        # 5. strip_leading_section_number() extended Roman/Sec prefixes vs untouched normal/hyphenated words
        for raw_title, expected in (
            ("I. The Hole Argument", "The Hole Argument"),
            ("II. Maudlin's Reply", "Maudlin's Reply"),
            ("Section II: Objections", "Objections"),
            ("Sec. II: Objections", "Objections"),
            ("II - Replies", "Replies"),
            ("II \u2014 Replies", "Replies"),
            ("In Defense of Presentism", "In Defense of Presentism"),
            ("I-language and Syntax", "I-language and Syntax"),
            ("V-shaped Trajectories", "V-shaped Trajectories"),
            ("X-ray Astronomy", "X-ray Astronomy"),
            ("I.E. Notation", "I.E. Notation"),
        ):
            with self.subTest(raw_title=raw_title):
                self.assertEqual(strip_leading_section_number(raw_title), expected)


if __name__ == "__main__":
    unittest.main()
