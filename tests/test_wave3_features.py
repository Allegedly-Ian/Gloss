"""Tests for Wave-3 features: Part Revision Snapshots, Coherent Batch Examples, and Paper Diagnostics."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gloss.db import Database, NotFoundError, SCHEMA_VERSION
from gloss.server import STATIC_DIR
from tests.helpers import (
    MockLibraryServer,
    MockLLMServer,
    RunningGlossServer,
    build_authentic_wave1_data_dir,
)


def _create_sample_paper_via_http(srv: RunningGlossServer) -> dict[str, Any]:
    st, paper = srv.request_json(
        "POST",
        "/api/papers",
        {
            "title": "Hole Argument & Structural Continuity",
            "thesis": "Metric essentialism resolves the hole argument without abandoning determinism.",
            "author": "A. Philosopher",
            "init_structure": False,
        },
    )
    assert st == 201
    pid = paper["id"]

    st, s1 = srv.request_json(
        "POST",
        f"/api/papers/{pid}/sections",
        {
            "title": "1. The Hole Argument",
            "job": "Set up Earman & Norton's indeterminism challenge.",
            "init_children": False,
        },
    )
    assert st == 201
    st, p1 = srv.request_json(
        "POST",
        f"/api/sections/{s1['id']}/paragraphs",
        {"job": "Define manifold substantivalism and Leibniz Equivalence.", "init_children": False},
    )
    assert st == 201
    st, pt1 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p1['id']}/parts",
        {
            "job": "Define manifold substantivalism.",
            "example_text": "Manifold substantivalism treats the bare point-set M as an independent entity.",
        },
    )
    assert st == 201
    st, pt2 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p1['id']}/parts",
        {
            "job": "Contrast substantivalism with Leibniz Equivalence.",
            "example_text": "",
        },
    )
    assert st == 201

    st, p2 = srv.request_json(
        "POST",
        f"/api/sections/{s1['id']}/paragraphs",
        {"job": "Derive the hole diffeomorphism indeterminism result.", "init_children": False},
    )
    assert st == 201
    st, pt3 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p2['id']}/parts",
        {
            "job": "State how a hole diffeomorphism splits future models.",
            "example_text": "",
        },
    )
    assert st == 201

    st, s2 = srv.request_json(
        "POST",
        f"/api/papers/{pid}/sections",
        {
            "title": "2. Metric Essentialism",
            "job": "Evaluate Maudlin's modal response.",
            "init_children": False,
        },
    )
    assert st == 201
    st, p3 = srv.request_json(
        "POST",
        f"/api/sections/{s2['id']}/paragraphs",
        {"job": "Show why metric essentialism blocks active hole diffeomorphisms.", "init_children": False},
    )
    assert st == 201
    st, pt4 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p3['id']}/parts",
        {
            "job": "Explain Maudlin's essential-metric constraint.",
            "example_text": "",
        },
    )
    assert st == 201

    return {
        "paper_id": pid,
        "s1": s1["id"],
        "s2": s2["id"],
        "p1": p1["id"],
        "p2": p2["id"],
        "p3": p3["id"],
        "pt1": pt1["id"],
        "pt2": pt2["id"],
        "pt3": pt3["id"],
        "pt4": pt4["id"],
    }


class PartRevisionSnapshotsTests(unittest.TestCase):
    def test_additive_v1_and_v2_migrations_to_v4_create_part_revisions_and_missing_indexes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="gloss-mig-v4-") as td:
            # 1. Authentic Wave-1 (user_version=1) -> v4 lossless upgrade
            w1_dir = Path(td) / "w1"
            build_authentic_wave1_data_dir(w1_dir)
            db1 = Database(w1_dir / "gloss.db")
            try:
                with db1.read_conn() as conn:
                    ver = int(conn.execute("PRAGMA user_version;").fetchone()[0])
                    self.assertEqual(ver, SCHEMA_VERSION)
                    tables = {
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    indexes = {
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='index'"
                        ).fetchall()
                    }
                    self.assertIn("part_revisions", tables)
                    self.assertIn("idx_part_revisions_part", indexes)
                    self.assertIn("idx_part_revisions_paper_part", indexes)
                    self.assertIn("idx_eval_runs_paper_part", indexes)
                    self.assertIn("idx_parts_accuracy_status", indexes)
                    self.assertIn("idx_papers_template_id", indexes)
                papers = db1.list_papers()
                self.assertGreaterEqual(len(papers), 1)
                tree = db1.get_paper_tree(papers[0]["id"])
                part_id = tree["sections"][0]["paragraphs"][0]["parts"][0]["id"]
                self.assertEqual(db1.list_part_revisions(part_id), [])
            finally:
                db1.close()

            # 2. Simulated v2 database missing secondary indexes -> upgraded to v4 restores all indexes
            v2_db_path = Path(td) / "v2.db"
            db_seed = Database(v2_db_path)
            db_seed.close()
            raw = sqlite3.connect(str(v2_db_path))
            try:
                raw.execute("DROP TABLE IF EXISTS part_revisions")
                raw.execute("DROP INDEX IF EXISTS idx_eval_runs_paper_part")
                raw.execute("DROP INDEX IF EXISTS idx_parts_accuracy_status")
                raw.execute("DROP INDEX IF EXISTS idx_papers_template_id")
                raw.execute("PRAGMA user_version = 2;")
                raw.commit()
            finally:
                raw.close()

            db2 = Database(v2_db_path)
            try:
                with db2.read_conn() as conn:
                    self.assertEqual(int(conn.execute("PRAGMA user_version;").fetchone()[0]), 4)
                    indexes = {
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='index'"
                        ).fetchall()
                    }
                    self.assertIn("idx_eval_runs_paper_part", indexes)
                    self.assertIn("idx_parts_accuracy_status", indexes)
                    self.assertIn("idx_papers_template_id", indexes)
                    self.assertIn("idx_part_revisions_part", indexes)
                    self.assertIn("idx_part_revisions_paper_part", indexes)
            finally:
                db2.close()

    def test_auto_snapshots_before_split_merge_adopt_example_accuracy_sweep_and_restore(
        self,
    ) -> None:
        with MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            mock_llm.responder = lambda provider, model, hdrs, body: json.dumps(
                {
                    "status": "green",
                    "summary": "Accurate formulation of manifold substantivalism.",
                    "rationale": "Matches the hole argument literature cleanly.",
                    "citations": [],
                }
            )
            st, _ = srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {
                        "provider": "openai",
                        "model": "gpt-4.1",
                        "base_url": mock_llm.base_url,
                    },
                    "api_keys": {"openai": "mock-oai-cred-wave3-revs-12345"},
                },
            )
            self.assertEqual(st, 200)

            ids = _create_sample_paper_via_http(srv)
            pt1 = ids["pt1"]
            pt2 = ids["pt2"]

            # Seed initial draft on pt1 and create a manual snapshot
            orig_draft = "Spacetime points exist independently of metric fields. Hole diffeomorphisms relocate fields."
            st, patched = srv.request_json("PATCH", f"/api/parts/{pt1}", {"draft_text": orig_draft})
            self.assertEqual(st, 200)
            self.assertEqual(patched["revision_count"], 0)

            st, manual_res = srv.request_json(
                "POST", f"/api/parts/{pt1}/revisions", {"reason": "manual"}
            )
            self.assertEqual(st, 201)
            self.assertEqual(manual_res["revision"]["reason"], "manual")
            self.assertEqual(manual_res["revision"]["draft_text"], orig_draft)
            self.assertEqual(srv.app.db.get_part(pt1)["revision_count"], 1)

            # 1. Accuracy sweep auto-snapshots prior draft_text (reason="accuracy_sweep")
            st, sweep_res = srv.request_json(
                "POST", f"/api/papers/{ids['paper_id']}/accuracy-sweep", {"force": True}
            )
            self.assertEqual(st, 200)
            self.assertEqual(sweep_res["evaluated_count"], 1)
            st, revs_after_sweep = srv.request_json("GET", f"/api/parts/{pt1}/revisions")
            self.assertEqual(st, 200)
            reasons = [r["reason"] for r in revs_after_sweep["revisions"]]
            self.assertEqual(reasons[0], "accuracy_sweep")
            self.assertIn("manual", reasons)

            # Re-sweeping the identical draft deduplicates consecutive accuracy_sweep snapshots
            st, _ = srv.request_json(
                "POST", f"/api/papers/{ids['paper_id']}/accuracy-sweep", {"force": True}
            )
            self.assertEqual(st, 200)
            st, revs_dedup = srv.request_json("GET", f"/api/parts/{pt1}/revisions")
            self.assertEqual(len(revs_dedup["revisions"]), len(revs_after_sweep["revisions"]))

            # 2. Adopt Example auto-snapshots prior draft_text before overwriting with example_text
            st, adopt_res = srv.request_json("POST", f"/api/parts/{pt1}/adopt-example", {})
            self.assertEqual(st, 200)
            self.assertEqual(adopt_res["snapshot_revision"]["reason"], "example_adoption")
            self.assertEqual(adopt_res["snapshot_revision"]["draft_text"], orig_draft)
            self.assertIn("bare point-set M", adopt_res["part"]["draft_text"])

            # Empty example_text is rejected cleanly with 400
            st_empty, err_empty = srv.request_json("POST", f"/api/parts/{pt2}/adopt-example", {})
            self.assertEqual(st_empty, 400)
            self.assertIn("example", err_empty["error"].lower())

            # 3. Non-destructive Restore auto-snapshots live draft as "pre_restore" and restores target
            manual_rev_id = manual_res["revision"]["id"]
            st, restore_res = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/revisions/{manual_rev_id}/restore",
                {"restore_job": False},
            )
            self.assertEqual(st, 200)
            self.assertEqual(restore_res["part"]["draft_text"], orig_draft)
            self.assertIsNotNone(restore_res["backup_revision"])
            self.assertEqual(restore_res["backup_revision"]["reason"], "pre_restore")
            self.assertIn("bare point-set M", restore_res["backup_revision"]["draft_text"])

            # Mismatched part_id/rev_id returns 404
            st_bad, _ = srv.request_json(
                "POST", f"/api/parts/{pt2}/revisions/{manual_rev_id}/restore", {}
            )
            self.assertEqual(st_bad, 404)

            # 4. Split auto-snapshots prior draft_text before splitting into two Parts
            st, split_res = srv.request_json(
                "POST", f"/api/parts/{pt1}/split", {"sentence_index": 1}
            )
            self.assertEqual(st, 200)
            self.assertEqual(split_res["snapshot_revision"]["reason"], "split")
            self.assertEqual(split_res["snapshot_revision"]["draft_text"], orig_draft)
            right_id = split_res["right_part"]["id"]

            # Create a manual revision on right_part too, then Merge back and verify BOTH snapshots + rebound history survive
            st, right_manual = srv.request_json(
                "POST", f"/api/parts/{right_id}/revisions", {"reason": "manual"}
            )
            self.assertEqual(st, 201)
            right_rev_id = right_manual["revision"]["id"]

            st, merge_res = srv.request_json(
                "POST", f"/api/parts/{pt1}/merge", {"direction": "next"}
            )
            self.assertEqual(st, 200)
            snap_reasons = [r["reason"] for r in merge_res["snapshot_revisions"]]
            self.assertIn("merge", snap_reasons)
            self.assertIn("merge_absorbed", snap_reasons)
            self.assertGreaterEqual(merge_res["rebound_revisions_count"], 1)

            st, final_revs = srv.request_json("GET", f"/api/parts/{pt1}/revisions")
            self.assertEqual(st, 200)
            all_ids = {r["id"] for r in final_revs["revisions"]}
            all_reasons = {r["reason"] for r in final_revs["revisions"]}
            self.assertIn(right_rev_id, all_ids)
            self.assertTrue(
                {"manual", "accuracy_sweep", "example_adoption", "pre_restore", "split", "merge", "merge_absorbed"}
                <= all_reasons
            )


class CoherentBatchExampleGenerationTests(unittest.TestCase):
    def test_section_and_paper_batch_examples_cohere_with_siblings_and_only_missing_default(
        self,
    ) -> None:
        with MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            captured_prompts: list[str] = []

            def responder(provider: str, model: str, hdrs: dict[str, str], body: dict[str, Any]) -> str:
                msgs = body.get("messages") or []
                user_msg = msgs[-1]["content"] if msgs else ""
                captured_prompts.append(user_msg)
                idx = len(captured_prompts)
                return json.dumps(
                    {
                        "example_text": f"Coherent example #{idx} advancing the argument step cleanly."
                    }
                )

            mock_llm.responder = responder
            st, _ = srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {
                        "provider": "openai",
                        "model": "gpt-4.1-mini",
                        "base_url": mock_llm.base_url,
                    },
                    "example_slot": "fast",
                    "api_keys": {"openai": "mock-oai-cred-wave3-ex-12345"},
                },
            )
            self.assertEqual(st, 200)

            ids = _create_sample_paper_via_http(srv)
            # In Section 1: pt1 ALREADY has an example; pt2 and pt3 are missing examples.
            # Default POST /api/sections/{id}/generate-examples must default to only_missing=True!
            st, sec_res = srv.request_json(
                "POST", f"/api/sections/{ids['s1']}/generate-examples", {}
            )
            self.assertEqual(st, 200)
            self.assertTrue(sec_res["only_missing"])
            self.assertEqual(sec_res["section_id"], ids["s1"])
            self.assertEqual(sec_res["total_parts"], 3)
            self.assertEqual(sec_res["skipped_count"], 1)
            self.assertEqual(sec_res["generated_count"], 2)
            self.assertEqual(len(captured_prompts), 2)

            # Prompt for pt2 (sibling of pt1) must include pt1's existing example & sibling job + section paragraph map!
            self.assertIn("Define manifold substantivalism.", captured_prompts[0])
            self.assertIn("bare point-set M", captured_prompts[0])
            self.assertIn("SECTION PARAGRAPH ARCHITECTURE", captured_prompts[0])
            self.assertIn("Derive the hole diffeomorphism indeterminism result.", captured_prompts[0])

            # Prompt for pt3 (paragraph 2 in Section 1) must see Paragraph 1's newly generated pt2 example!
            self.assertIn("Coherent example #1 advancing the argument step cleanly", captured_prompts[1])

            # Paper-level batch with default only_missing=True should ONLY generate pt4 in Section 2
            captured_prompts.clear()
            st, paper_res = srv.request_json(
                "POST", f"/api/papers/{ids['paper_id']}/generate-examples", {}
            )
            self.assertEqual(st, 200)
            self.assertTrue(paper_res["only_missing"])
            self.assertEqual(paper_res["total_parts"], 4)
            self.assertEqual(paper_res["skipped_count"], 3)
            self.assertEqual(paper_res["generated_count"], 1)
            self.assertEqual(paper_res["parts"][0]["id"], ids["pt4"])

            # Full regeneration (only_missing=False) on Section 1 regenerates all 3 Parts, ignoring stale later examples
            captured_prompts.clear()
            st, regen_res = srv.request_json(
                "POST",
                f"/api/sections/{ids['s1']}/generate-examples",
                {"only_missing": False},
            )
            self.assertEqual(st, 200)
            self.assertFalse(regen_res["only_missing"])
            self.assertEqual(regen_res["generated_count"], 3)
            self.assertEqual(regen_res["skipped_count"], 0)
            # When regenerating pt1 first, stale pt2 example (#1) must be hidden so pt1 establishes fresh continuity
            self.assertNotIn("Coherent example #1", captured_prompts[0])
            # When regenerating pt2 second, newly generated pt1 example (from captured_prompts[0]) IS passed forward!
            self.assertIn("Coherent example #1", captured_prompts[1])

            # Validation errors: non-bool only_missing and invalid slot -> 400; missing section -> 404
            st_bad, _ = srv.request_json(
                "POST", f"/api/sections/{ids['s1']}/generate-examples", {"only_missing": "yes"}
            )
            self.assertEqual(st_bad, 400)
            st_slot, _ = srv.request_json(
                "POST", f"/api/sections/{ids['s1']}/generate-examples", {"slot": "bogus"}
            )
            self.assertEqual(st_slot, 400)
            st_404, _ = srv.request_json("POST", "/api/sections/999999/generate-examples", {})
            self.assertEqual(st_404, 404)


class PaperArgumentChainDiagnosticsTests(unittest.TestCase):
    def test_diagnostics_flags_all_five_categories_and_reaches_clean_state(self) -> None:
        with MockLibraryServer() as mock_lib, MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            st, _ = srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {
                        "provider": "openai",
                        "model": "gpt-4.1",
                        "base_url": mock_llm.base_url,
                    },
                    "fast": {
                        "provider": "openai",
                        "model": "gpt-4.1-mini",
                        "base_url": mock_llm.base_url,
                    },
                    "api_keys": {"openai": "mock-oai-cred-wave3-diag-12345"},
                    "library_url": mock_lib.base_url,
                    "library_password": mock_lib.password,
                },
            )
            self.assertEqual(st, 200)
            st, conn_res = srv.request_json("POST", "/api/library/connect", {})
            self.assertEqual(st, 200)
            self.assertTrue(conn_res["connected"])

            ids = _create_sample_paper_via_http(srv)
            pid = ids["paper_id"]
            pt1, pt2, pt3, pt4 = ids["pt1"], ids["pt2"], ids["pt3"], ids["pt4"]

            # Attach reading so quote verification works against Earman & Norton (1987)
            st, _ = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": pid,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(st, 201)

            # pt1: 4 sentences (over budget!) + unverified bogus direct quote (>=20 chars) + never graded
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {
                    "draft_text": (
                        'Earman and Norton write "this fabricated sentence never appears in the paper". '
                        "Second sentence expands the setup. "
                        "Third sentence adds detail. "
                        "Fourth sentence exceeds the strict 1-3 sentence Part budget."
                    )
                },
            )
            self.assertEqual(st, 200)

            # pt2: clean 1 sentence with REAL verbatim quote, graded RED
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt2}",
                {
                    "draft_text": (
                        'Earman and Norton define "Leibniz Equivalence: Diffeomorphic models represent the same physical situation." '
                        "Substantivalists deny this principle."
                    )
                },
            )
            self.assertEqual(st, 200)

            # pt3: clean 1 sentence, graded YELLOW then edited -> stale + yellow blocker
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt3}",
                {"draft_text": "Active hole diffeomorphisms yield distinct future metric distributions."},
            )
            self.assertEqual(st, 200)

            # Grade pt2 as RED and pt3 as YELLOW via frontier mock
            verdicts = iter(
                [
                    {
                        "status": "red",
                        "summary": "Misstates Leibniz Equivalence scope.",
                        "rationale": "Overstates what manifold substantivalism entails.",
                        "citations": [],
                    },
                    {
                        "status": "yellow",
                        "summary": "Clarify active vs passive diffeomorphisms.",
                        "rationale": "Terminology needs sharpening.",
                        "citations": [],
                    },
                ]
            )
            mock_llm.responder = lambda p, m, h, b: json.dumps(next(verdicts))
            st, _ = srv.request_json("POST", f"/api/parts/{pt2}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)
            st, _ = srv.request_json("POST", f"/api/parts/{pt3}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)

            # Edit pt3 slightly after grading so it becomes edited_since_grade stale
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt3}",
                {"draft_text": "Active hole diffeomorphisms split future metric distributions inside the hole."},
            )
            self.assertEqual(st, 200)

            # Run diagnostics!
            st, diag = srv.request_json("GET", f"/api/papers/{pid}/diagnostics")
            self.assertEqual(st, 200)
            self.assertEqual(diag["paper_id"], pid)
            self.assertEqual(diag["health"], "blocked")
            self.assertFalse(diag["ready_to_export"])

            # 1. Over-budget (>3 sentences): pt1 (4 sentences)
            self.assertEqual([x["part_id"] for x in diag["over_budget_parts"]], [pt1])
            self.assertEqual(diag["over_budget_parts"][0]["sentence_count"], 4)
            self.assertEqual(diag["over_budget_parts"][0]["excess_sentences"], 1)

            # 2. Stale/ungraded drafted parts: pt1 (never_graded) and pt3 (edited_since_grade)
            stale_by_id = {x["part_id"]: x for x in diag["stale_accuracy_parts"]}
            self.assertEqual(set(stale_by_id.keys()), {pt1, pt3})
            self.assertEqual(stale_by_id[pt1]["reason"], "never_graded")
            self.assertEqual(stale_by_id[pt3]["reason"], "edited_since_grade")

            # 3. Unverified direct quotations: pt1 flagged, pt2 NOT flagged (exact quote verified during check-accuracy!)
            self.assertEqual([x["part_id"] for x in diag["unverified_quote_parts"]], [pt1])
            self.assertEqual(diag["unverified_quote_parts"][0]["unverified_count"], 1)

            # 4. Red/Yellow accuracy blockers: Red (pt2) sorted BEFORE Yellow (pt3)
            self.assertEqual([x["part_id"] for x in diag["accuracy_blockers"]], [pt2, pt3])
            self.assertEqual([x["severity"] for x in diag["accuracy_blockers"]], ["red", "yellow"])
            self.assertEqual(diag["issue_counts"]["red_blockers"], 1)
            self.assertEqual(diag["issue_counts"]["yellow_blockers"], 1)

            # 5. Incomplete paragraphs: all 3 paragraphs currently uncoached/incomplete
            self.assertEqual(len(diag["incomplete_paragraphs"]), 3)

            # Now test a completely CLEAN paper -> health="clean", ready_to_export=True, total_issues=0
            st, clean_paper = srv.request_json(
                "POST",
                "/api/papers",
                {
                    "title": "Clean Paper",
                    "thesis": "A crisp thesis.",
                    "author": "Author",
                    "init_structure": False,
                },
            )
            self.assertEqual(st, 201)
            cpid = clean_paper["id"]
            st, cs1 = srv.request_json(
                "POST",
                f"/api/papers/{cpid}/sections",
                {"title": "Intro", "job": "Introduce.", "init_children": False},
            )
            st, cp1 = srv.request_json(
                "POST",
                f"/api/sections/{cs1['id']}/paragraphs",
                {"job": "State claim.", "init_children": False},
            )
            st, cpt1 = srv.request_json(
                "POST",
                f"/api/paragraphs/{cp1['id']}/parts",
                {"job": "State claim cleanly."},
            )
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{cpt1['id']}",
                {"draft_text": "Spacetime points inherit their identity from the metric field."},
            )
            self.assertEqual(st, 200)

            # Coach to "satisfied" and grade to "green"
            mock_llm.responder = lambda p, m, h, b: json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Stated claim cleanly."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences used.",
                }
            )
            st, coach_res = srv.request_json(
                "POST",
                f"/api/parts/{cpt1['id']}/coach",
                {"draft_text": "Spacetime points inherit their identity from the metric field.", "seq": 1},
            )
            self.assertEqual(st, 200)
            self.assertEqual(coach_res["coach_feedback"]["job_state"], "satisfied")

            mock_llm.responder = lambda p, m, h, b: json.dumps(
                {
                    "status": "green",
                    "summary": "Clean and accurate.",
                    "rationale": "No errors.",
                    "citations": [],
                }
            )
            st, _ = srv.request_json("POST", f"/api/parts/{cpt1['id']}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)

            st, clean_diag = srv.request_json("GET", f"/api/papers/{cpid}/diagnostics")
            self.assertEqual(st, 200)
            self.assertEqual(clean_diag["health"], "clean")
            self.assertTrue(clean_diag["ready_to_export"])
            self.assertEqual(clean_diag["issue_counts"]["total_issues"], 0)

            # Missing paper -> 404
            st_404, _ = srv.request_json("GET", "/api/papers/999999/diagnostics")
            self.assertEqual(st_404, 404)


class Wave3FrontendAndDocsContractTests(unittest.TestCase):
    def test_wave3_ui_contracts_and_audit_0004_ux_guards(self) -> None:
        js_dir = STATIC_DIR / "js"
        api_js = (js_dir / "api.js").read_text(encoding="utf-8")
        app_js = (js_dir / "app.js").read_text(encoding="utf-8")
        editor_js = (js_dir / "editor.js").read_text(encoding="utf-8")
        modals_js = (js_dir / "modals.js").read_text(encoding="utf-8")
        library_js = (js_dir / "library.js").read_text(encoding="utf-8")
        state_js = (js_dir / "state.js").read_text(encoding="utf-8")
        sentences_js = (js_dir / "sentences.js").read_text(encoding="utf-8")
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")

        # Wave-3 API methods
        for sym in (
            "getPaperDiagnostics:",
            "listPartRevisions:",
            "createPartRevision:",
            "restorePartRevision:",
            "adoptPartExample:",
            "generateSectionExamples:",
            "generatePaperExamples:",
        ):
            self.assertIn(sym, api_js)

        # Revision Snapshots drawer & Adopt Example UI
        for sym in (
            "data-revisions-drawer",
            'data-action="toggle-revisions"',
            'data-action="save-part-revision"',
            'data-action="restore-part-revision"',
            'data-action="adopt-part-example"',
            'data-action="generate-section-examples"',
            'data-action="regenerate-section-examples"',
            'data-action="generate-paper-examples"',
            'data-action="regenerate-paper-examples"',
        ):
            self.assertIn(sym, editor_js)

        # Diagnostics modal + Alt+D shortcut + Jump-to-Part
        self.assertIn('id="open-diagnostics-btn"', index_html)
        self.assertIn("openDiagnosticsModal", modals_js)
        self.assertIn("openDiagnosticsModal", app_js)
        self.assertIn('ev.code === "KeyD"', app_js)
        self.assertIn('ev.code === "KeyE"', app_js)
        self.assertIn('ev.code === "KeyF"', app_js)

        # Audit_0004 fixes: autosave/coach races, modal focus/backdrop, library reset, responsive CSS, Backspace guard
        self.assertIn("autosaveGeneration", state_js)
        self.assertIn("cancelAutosaveTimer", state_js)
        self.assertIn("flushAutosaveKeys", state_js)
        self.assertIn("beforeunload", app_js)
        self.assertIn("stopImmediatePropagation", modals_js)
        self.assertIn("pointerDownOnBackdrop", modals_js)
        self.assertIn("resetLibraryPaperState", library_js)
        self.assertIn("/^(?:delete|history)/i", sentences_js)
        self.assertIn("Object.hasOwn(", editor_js)
        self.assertIn("scroll-margin-top", app_css)
        self.assertIn(".part-revisions-drawer", app_css)
        self.assertIn(".diag-summary-banner", app_css)

    def test_readme_documents_quickstart_cli_mcp_byok_shortcuts_and_tests(self) -> None:
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
        for needle in (
            "python3 -m gloss",
            "--host",
            "--port",
            "--data-dir",
            "--db",
            "--no-scheduler",
            "--no-seed",
            "--quiet",
            "OAuth 2.1",
            "PKCE",
            "gemini",
            "anthropic",
            "openai",
            "Alt+D",
            "Alt+F",
            "Alt+E",
            "Alt+ArrowDown",
            "Ctrl+Enter",
            "part_revisions",
            "/api/sections/{id}/generate-examples",
            "/api/papers/{id}/diagnostics",
            "python3 -m compileall -q gloss tests",
            "python3 -m unittest discover -s tests -p 'test_*.py' -v",
        ):
            self.assertIn(needle, readme, f"README.md missing expected section/token: {needle}")


if __name__ == "__main__":
    unittest.main()
