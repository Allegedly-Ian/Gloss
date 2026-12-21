"""Comprehensive integration, invariant, polish, and UI/ESM contract tests for Wave-4 features.

Covers:
1. Cross-paragraph Part reparenting (`Database.move_part` & `POST /api/parts/{id}/move`)
2. Atomic Paper duplication (`Database.duplicate_paper` & `POST /api/papers/{id}/duplicate`)
3. Read-only Accuracy Sweep Preview (`AccuracyService.preview_paper_sweep` & `GET /api/papers/{id}/accuracy-preview`)
4. Wave-3 polish (`resolve_data_paths()` `--db` without `--data-dir` docs/behavior, `gloss/db.py` cleanup)
   and Wave-4 UI/ES2022 module contracts (with optional `shutil.which("node")` check).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import Database, NotFoundError, ValidationError, compute_paragraph_job_rollup
from gloss.server import STATIC_DIR
from gloss.text_metrics import compute_part_grade_hash, split_academic_sentences
from tests.helpers import MockLibraryServer, MockLLMServer, RunningGlossServer


REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_two_section_paper(srv: RunningGlossServer, *, title: str = "Hole Argument Workbench") -> dict[str, Any]:
    """Create a structured 2-section, 3-paragraph, 4-part paper over HTTP for Wave-4 tests."""
    st, paper = srv.request_json(
        "POST",
        "/api/papers",
        {
            "title": title,
            "thesis": "Metric essentialism blocks active hole diffeomorphisms without sacrificing determinism.",
            "author": "E. Noether",
            "init_structure": False,
        },
    )
    assert st == 201, paper
    pid = int(paper["id"])

    st, s1 = srv.request_json(
        "POST",
        f"/api/papers/{pid}/sections",
        {
            "title": "1. The Hole Indeterminism Threat",
            "job": "Formulate manifold substantivalism and the hole diffeomorphism challenge.",
            "init_children": False,
        },
    )
    assert st == 201
    st, p1 = srv.request_json(
        "POST",
        f"/api/sections/{s1['id']}/paragraphs",
        {
            "job": "Define manifold substantivalism and Leibniz Equivalence.",
            "init_children": False,
        },
    )
    assert st == 201
    st, pt1 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p1['id']}/parts",
        {
            "job": "State bare-manifold point identity.",
            "example_text": "Manifold substantivalism treats spacetime points as individuated prior to metric fields.",
        },
    )
    assert st == 201
    st, pt2 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p1['id']}/parts",
        {
            "job": "Contrast bare points with Leibniz Equivalence.",
            "example_text": "Leibniz Equivalence identifies diffeomorphic models as one physical world.",
        },
    )
    assert st == 201

    st, p2 = srv.request_json(
        "POST",
        f"/api/sections/{s1['id']}/paragraphs",
        {
            "job": "Derive apparent failure of determinism inside the hole region.",
            "init_children": False,
        },
    )
    assert st == 201
    st, pt3 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p2['id']}/parts",
        {
            "job": "Construct interior hole diffeomorphism d on region H.",
            "example_text": "",
        },
    )
    assert st == 201

    st, s2 = srv.request_json(
        "POST",
        f"/api/papers/{pid}/sections",
        {
            "title": "2. Metric Essentialism",
            "job": "Evaluate Maudlin's essentialist solution and modal cost.",
            "init_children": False,
        },
    )
    assert st == 201
    st, p3 = srv.request_json(
        "POST",
        f"/api/sections/{s2['id']}/paragraphs",
        {
            "job": "Explain why essential metric relations block active hole permutations.",
            "init_children": False,
        },
    )
    assert st == 201
    st, pt4 = srv.request_json(
        "POST",
        f"/api/paragraphs/{p3['id']}/parts",
        {
            "job": "State Maudlin's essentialist thesis for spacetime points.",
            "example_text": "",
        },
    )
    assert st == 201

    return {
        "paper_id": pid,
        "s1": int(s1["id"]),
        "s2": int(s2["id"]),
        "p1": int(p1["id"]),
        "p2": int(p2["id"]),
        "p3": int(p3["id"]),
        "pt1": int(pt1["id"]),
        "pt2": int(pt2["id"]),
        "pt3": int(pt3["id"]),
        "pt4": int(pt4["id"]),
    }


def _configure_mock_llm_and_library(
    srv: RunningGlossServer,
    mock_llm: MockLLMServer,
    mock_lib: MockLibraryServer | None = None,
    *,
    openai_key: str = "sk-wave4-openai-secret-9876",
) -> None:
    payload: dict[str, Any] = {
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
        "example_slot": "fast",
        "api_keys": {"openai": openai_key},
    }
    if mock_lib is not None:
        payload["library_url"] = mock_lib.base_url
        payload["library_password"] = mock_lib.password
    st, _ = srv.request_json("PUT", "/api/settings", payload)
    assert st == 200
    if mock_lib is not None:
        st_conn, conn_res = srv.request_json("POST", "/api/library/connect", {})
        assert st_conn == 200 and conn_res["connected"]


class CrossParagraphMovePartTests(unittest.TestCase):
    def _assert_contiguous_part_positions(self, srv: RunningGlossServer, paper_id: int) -> dict[int, list[int]]:
        st, tree = srv.request_json("GET", f"/api/papers/{paper_id}")
        self.assertEqual(st, 200)
        by_para: dict[int, list[int]] = {}
        for sec in tree["sections"]:
            for para in sec["paragraphs"]:
                parts = para["parts"]
                positions = [pt["position"] for pt in parts]
                self.assertEqual(
                    positions,
                    list(range(len(parts))),
                    f"Non-contiguous Part positions in paragraph {para['id']}: {positions}",
                )
                for pt in parts:
                    self.assertEqual(pt["paragraph_id"], para["id"])
                by_para[int(para["id"])] = [int(pt["id"]) for pt in parts]
        return by_para

    def test_same_paragraph_move_regression_and_response_contract(self) -> None:
        with MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm)
            ids = _seed_two_section_paper(srv)
            pid, p1, pt1, pt2 = ids["paper_id"], ids["p1"], ids["pt1"], ids["pt2"]

            # Seed draft + coach pt1 so coach_seq is non-zero before same-paragraph reordering
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {"draft_text": "Bare spacetime points carry primitive trans-world identity."},
            )
            self.assertEqual(st, 200)
            mock_llm.responder = lambda p, m, h, b: json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Defined bare point identity."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences.",
                }
            )
            st, coached = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/coach",
                {"draft_text": "Bare spacetime points carry primitive trans-world identity.", "seq": 3},
            )
            self.assertEqual(st, 200)
            seq_before = coached["part"]["coach_seq"]
            self.assertGreaterEqual(seq_before, 3)

            # 1. Legacy direction="down" move within same paragraph
            st, moved_down = srv.request_json(
                "POST", f"/api/parts/{pt1}/move", {"direction": "down"}
            )
            self.assertEqual(st, 200)
            self.assertEqual(moved_down["id"], pt1)
            self.assertEqual(moved_down["part"]["id"], pt1)
            self.assertEqual(moved_down["paragraph_id"], p1)
            self.assertEqual(moved_down["position"], 1)
            self.assertFalse(moved_down["moved_across_paragraphs"])
            self.assertFalse(moved_down["reparented"])
            self.assertEqual(moved_down["source_paragraph_id"], p1)
            self.assertEqual(moved_down["target_paragraph_id"], p1)
            self.assertEqual(moved_down["coach_seq"], seq_before)
            self.assertEqual(
                moved_down["source_paragraph_rollup"],
                moved_down["target_paragraph_rollup"],
            )
            self.assertEqual(self._assert_contiguous_part_positions(srv, pid)[p1], [pt2, pt1])

            # 2. Explicit same-paragraph paragraph_id + position=0
            st, moved_zero = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p1, "position": 0},
            )
            self.assertEqual(st, 200)
            self.assertFalse(moved_zero["moved_across_paragraphs"])
            self.assertEqual(moved_zero["position"], 0)
            self.assertEqual(moved_zero["coach_seq"], seq_before)
            self.assertEqual(self._assert_contiguous_part_positions(srv, pid)[p1], [pt1, pt2])

    def test_cross_paragraph_within_and_across_sections_empty_paragraphs_and_renumbering(
        self,
    ) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            ids = _seed_two_section_paper(srv)
            pid = ids["paper_id"]
            p1, p2, p3 = ids["p1"], ids["p2"], ids["p3"]
            pt1, pt2, pt3, pt4 = ids["pt1"], ids["pt2"], ids["pt3"], ids["pt4"]

            # Create an initially empty paragraph p4 in Section 2
            st, p4_obj = srv.request_json(
                "POST",
                f"/api/sections/{ids['s2']}/paragraphs",
                {"job": "Conclude modal comparison.", "init_children": False},
            )
            self.assertEqual(st, 201)
            p4 = int(p4_obj["id"])
            self.assertEqual(self._assert_contiguous_part_positions(srv, pid)[p4], [])

            # 1. Cross-paragraph within Section 1: move pt1 from p1 -> p2 at position=0
            st, m1 = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p2, "position": 0},
            )
            self.assertEqual(st, 200)
            self.assertTrue(m1["moved_across_paragraphs"])
            self.assertTrue(m1["reparented"])
            self.assertEqual(m1["source_paragraph_id"], p1)
            self.assertEqual(m1["target_paragraph_id"], p2)
            self.assertEqual(m1["paragraph_id"], p2)
            self.assertEqual(m1["position"], 0)
            by_para = self._assert_contiguous_part_positions(srv, pid)
            self.assertEqual(by_para[p1], [pt2])
            self.assertEqual(by_para[p2], [pt1, pt3])

            # 2. Empty source paragraph completely: move sole remaining pt2 from p1 into empty target p4
            st, m2 = srv.request_json(
                "POST",
                f"/api/parts/{pt2}/move",
                {"target_paragraph_id": p4, "position": 99},
            )
            self.assertEqual(st, 200)
            self.assertTrue(m2["moved_across_paragraphs"])
            self.assertEqual(m2["paragraph_id"], p4)
            self.assertEqual(m2["position"], 0)
            self.assertEqual(m2["source_paragraph_rollup"]["total_parts"], 0)
            self.assertEqual(m2["source_paragraph_rollup"]["status"], "not_started")
            self.assertEqual(m2["source_paragraph_rollup"]["summary"], "No parts yet.")
            self.assertEqual(m2["target_paragraph_rollup"]["total_parts"], 1)
            by_para = self._assert_contiguous_part_positions(srv, pid)
            self.assertEqual(by_para[p1], [])
            self.assertEqual(by_para[p4], [pt2])

            # 3. Cross-section move appending when position is omitted (p2 -> p3), plus matching aliases
            st, m3 = srv.request_json(
                "POST",
                f"/api/parts/{pt3}/move",
                {"paragraph_id": p3, "target_paragraph_id": p3},
            )
            self.assertEqual(st, 200)
            self.assertTrue(m3["moved_across_paragraphs"])
            self.assertEqual(m3["paragraph_id"], p3)
            self.assertEqual(m3["position"], 1)
            by_para = self._assert_contiguous_part_positions(srv, pid)
            self.assertEqual(by_para[p2], [pt1])
            self.assertEqual(by_para[p3], [pt4, pt3])

            # 4. Middle insertion into 2-part paragraph p3 at position=1
            st, m4 = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p3, "position": 1},
            )
            self.assertEqual(st, 200)
            self.assertEqual(m4["position"], 1)
            by_para = self._assert_contiguous_part_positions(srv, pid)
            self.assertEqual(by_para[p2], [])
            self.assertEqual(by_para[p3], [pt4, pt1, pt3])

    def test_cross_paragraph_move_preserves_history_readings_bumps_seq_and_updates_rollups_and_cascade(
        self,
    ) -> None:
        with MockLibraryServer() as mock_lib, MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm, mock_lib)
            ids = _seed_two_section_paper(srv)
            pid = ids["paper_id"]
            p1, p3 = ids["p1"], ids["p3"]
            pt1, pt2, pt4 = ids["pt1"], ids["pt2"], ids["pt4"]

            # Attach a part-scoped reading directly to pt1 AND a paragraph-scoped reading to p3
            st, part_reading = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "part",
                    "scope_id": pt1,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(st, 201)

            st, para3_reading = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paragraph",
                    "scope_id": p3,
                    "doc_id": "maudlin-1988",
                    "kind": "pages",
                    "start_page": 5,
                    "end_page": 5,
                    "pull": True,
                },
            )
            self.assertEqual(st, 201)

            # Draft pt1, pt2, pt4
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {"draft_text": "Spacetime points exist prior to any dynamical metric field on M."},
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt2}",
                {"draft_text": "Leibniz Equivalence treats diffeomorphic models as physically identical."},
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt4}",
                {"draft_text": "Maudlin holds that spacetime points bear metric relations essentially."},
            )
            self.assertEqual(st, 200)

            # Create manual revision snapshot on pt1
            st, rev_created = srv.request_json(
                "POST", f"/api/parts/{pt1}/revisions", {"reason": "manual"}
            )
            self.assertEqual(st, 201)
            manual_rev_id = rev_created["revision"]["id"]

            # Coach pt1 to satisfied (setting coach_seq = 4)
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Stated bare point identity."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences.",
                }
            )
            st, coach_res = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/coach",
                {
                    "draft_text": "Spacetime points exist prior to any dynamical metric field on M.",
                    "seq": 4,
                },
            )
            self.assertEqual(st, 200)
            seq_before_move = coach_res["part"]["coach_seq"]
            self.assertEqual(seq_before_move, 4)

            # Grade pt1 accuracy to GREEN in p1 (only part_reading is in cascade; p3's reading is not!)
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "status": "green",
                    "summary": "Accurate characterization of manifold substantivalism.",
                    "rationale": "Supported by Earman & Norton p. 518.",
                    "citations": [{"source": "Earman & Norton 1987", "locator": "p. 518"}],
                }
            )
            st, eval_res = srv.request_json(
                "POST", f"/api/parts/{pt1}/accuracy-check", {"force": True}
            )
            self.assertEqual(st, 200)
            self.assertEqual(eval_res["part"]["accuracy_status"], "green")
            self.assertFalse(eval_res["part"]["accuracy_stale"])
            self.assertFalse(eval_res["part"]["modified_since_last_grade"])
            self.assertEqual(eval_res["part"]["effective_readings_count"], 1)

            st, evals_before = srv.request_json("GET", f"/api/parts/{pt1}/evaluations")
            self.assertEqual(st, 200)
            self.assertEqual(len(evals_before["evaluations"]), 1)
            eval_run_id = evals_before["evaluations"][0]["id"]

            st, revs_before = srv.request_json("GET", f"/api/parts/{pt1}/revisions")
            self.assertEqual(st, 200)
            rev_ids_before = [r["id"] for r in revs_before["revisions"]]
            self.assertIn(manual_rev_id, rev_ids_before)

            # Synthesize AI paragraph rollups on BOTH p1 (source) and p3 (target) so rollup_stale == False
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "rollup_state": "partial",
                    "summary": "Paragraph argument underway.",
                    "fulfilled_aspects": ["Opening claim drafted."],
                    "remaining_gaps": ["Complete remaining synthesis."],
                    "coherence_note": "Clear progression.",
                }
            )
            st, r_p1 = srv.request_json(
                "POST", f"/api/paragraphs/{p1}/rollup", {"use_ai": True, "force": True}
            )
            self.assertEqual(st, 200)
            self.assertFalse(r_p1["rollup_stale"])
            st, r_p3 = srv.request_json(
                "POST", f"/api/paragraphs/{p3}/rollup", {"use_ai": True, "force": True}
            )
            self.assertEqual(st, 200)
            self.assertFalse(r_p3["rollup_stale"])

            # Move pt1 across sections from p1 -> p3 (which has para3_reading attached!)
            st, moved = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p3, "position": 0},
            )
            self.assertEqual(st, 200)
            self.assertEqual(moved["id"], pt1)
            self.assertTrue(moved["moved_across_paragraphs"])
            self.assertEqual(moved["coach_seq"], seq_before_move + 1)

            # Both source and target paragraph rollups updated and marked rollup_stale=True atomically
            self.assertEqual(moved["source_paragraph_rollup"]["total_parts"], 1)
            self.assertEqual(moved["source_paragraph_rollup"]["satisfied_parts"], 0)
            self.assertEqual(moved["target_paragraph_rollup"]["total_parts"], 2)
            self.assertEqual(moved["target_paragraph_rollup"]["satisfied_parts"], 1)
            self.assertTrue(moved["source_paragraph"]["rollup_stale"])
            self.assertTrue(moved["target_paragraph"]["rollup_stale"])

            # Reading-cascade shift: pt1 now inherits p3's paragraph-scoped reading alongside its own part reading!
            self.assertEqual(moved["effective_readings_count"], 2)
            self.assertNotEqual(moved["current_grade_hash"], moved["last_graded_hash"])
            self.assertTrue(moved["accuracy_stale"])
            self.assertTrue(moved["modified_since_last_grade"])

            # Preserved revisions, evaluations, and part-scoped readings
            st, revs_after = srv.request_json("GET", f"/api/parts/{pt1}/revisions")
            self.assertEqual(st, 200)
            self.assertEqual([r["id"] for r in revs_after["revisions"]], rev_ids_before)

            st, evals_after = srv.request_json("GET", f"/api/parts/{pt1}/evaluations")
            self.assertEqual(st, 200)
            self.assertEqual([e["id"] for e in evals_after["evaluations"]], [eval_run_id])

            st, cascaded = srv.request_json("GET", f"/api/papers/{pid}/readings?part_id={pt1}")
            self.assertEqual(st, 200)
            self.assertEqual(
                {r["id"] for r in cascaded["readings"]},
                {part_reading["id"], para3_reading["id"]},
            )

            # Moving pt1 BACK to p1 restores its original reading cascade, returning accuracy_stale to False!
            st, moved_back = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p1, "position": 0},
            )
            self.assertEqual(st, 200)
            self.assertEqual(moved_back["effective_readings_count"], 1)
            self.assertEqual(moved_back["current_grade_hash"], moved_back["last_graded_hash"])
            self.assertFalse(moved_back["accuracy_stale"])
            self.assertFalse(moved_back["modified_since_last_grade"])
            self.assertEqual(moved_back["coach_seq"], seq_before_move + 2)

    def test_move_part_validation_and_error_contracts(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            ids_a = _seed_two_section_paper(srv, title="Paper Alpha")
            ids_b = _seed_two_section_paper(srv, title="Paper Beta")
            pt1_a = ids_a["pt1"]
            p2_a = ids_a["p2"]
            p1_b = ids_b["p1"]

            # 1. Cross-paper reparenting rejected with 400 and zero state mutation
            st_cross, err_cross = srv.request_json(
                "POST",
                f"/api/parts/{pt1_a}/move",
                {"paragraph_id": p1_b, "position": 0},
            )
            self.assertEqual(st_cross, 400)
            self.assertIn("different paper", err_cross["error"].lower())
            self.assertEqual(srv.app.db.get_part(pt1_a)["paragraph_id"], ids_a["p1"])

            # 2. Combining direction with cross-paragraph target_paragraph_id -> 400
            st_dir, err_dir = srv.request_json(
                "POST",
                f"/api/parts/{pt1_a}/move",
                {"paragraph_id": p2_a, "direction": "down"},
            )
            self.assertEqual(st_dir, 400)
            self.assertIn("direction", err_dir["error"].lower())

            # 3. Conflicting paragraph_id vs target_paragraph_id -> 400
            st_conf, _ = srv.request_json(
                "POST",
                f"/api/parts/{pt1_a}/move",
                {"paragraph_id": ids_a["p1"], "target_paragraph_id": p2_a, "position": 0},
            )
            self.assertEqual(st_conf, 400)

            # 4. Negative position, boolean position, and empty payload -> 400
            st_neg, _ = srv.request_json(
                "POST", f"/api/parts/{pt1_a}/move", {"paragraph_id": p2_a, "position": -1}
            )
            self.assertEqual(st_neg, 400)
            with self.assertRaises(ValidationError):
                srv.app.db.move_part(pt1_a, position=-1, target_paragraph_id=p2_a)

            st_bool, _ = srv.request_json(
                "POST", f"/api/parts/{pt1_a}/move", {"paragraph_id": p2_a, "position": True}
            )
            self.assertEqual(st_bool, 400)

            st_empty, _ = srv.request_json("POST", f"/api/parts/{pt1_a}/move", {})
            self.assertEqual(st_empty, 400)

            # 5. Missing part_id and missing target paragraph_id -> 404
            st_missing_pt, _ = srv.request_json(
                "POST", "/api/parts/999999/move", {"position": 0}
            )
            self.assertEqual(st_missing_pt, 404)

            st_missing_para, _ = srv.request_json(
                "POST",
                f"/api/parts/{pt1_a}/move",
                {"paragraph_id": 999999, "position": 0},
            )
            self.assertEqual(st_missing_para, 404)

            # 6. Wrong HTTP method -> 405
            st_405, _ = srv.request_json("GET", f"/api/parts/{pt1_a}/move")
            self.assertEqual(st_405, 405)

    def test_cross_paragraph_move_bumps_coach_seq_and_rejects_inflight_old_paragraph_coach_result(
        self,
    ) -> None:
        with MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm)
            ids = _seed_two_section_paper(srv)
            p1, p2, pt1 = ids["p1"], ids["p2"], ids["pt1"]

            draft = "Bare spacetime points carry primitive trans-world identity across models."
            st, patched = srv.request_json(
                "PATCH", f"/api/parts/{pt1}", {"draft_text": draft}
            )
            self.assertEqual(st, 200)
            job_text = patched["job"]

            # Seed an initial baseline coach result in p1 (seq=2)
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "job_state": "partial",
                    "fulfilled": ["Initial p1 coaching baseline."],
                    "what_else_to_write": ["Contrast with Leibniz Equivalence."],
                    "sentence_note": "1 of 3 sentences.",
                }
            )
            st, initial_coach = srv.request_json(
                "POST", f"/api/parts/{pt1}/coach", {"draft_text": draft, "seq": 2}
            )
            self.assertEqual(st, 200)
            self.assertFalse(initial_coach["stale"])
            self.assertEqual(initial_coach["part"]["coach_seq"], 2)

            # Launch an in-flight coach request from old paragraph p1 and pause inside the LLM call
            llm_entered = threading.Event()
            allow_llm_finish = threading.Event()

            def _slow_old_paragraph_coach(pr: str, mo: str, hd: Any, bo: Any) -> str:
                llm_entered.set()
                assert allow_llm_finish.wait(timeout=5.0), "Timed out waiting to resume LLM"
                return json.dumps(
                    {
                        "job_state": "satisfied",
                        "fulfilled": ["Stale old-paragraph coach verdict."],
                        "what_else_to_write": [],
                        "sentence_note": "Should be rejected as stale after move_part.",
                    }
                )

            mock_llm.responder = _slow_old_paragraph_coach
            inflight_box: dict[str, Any] = {}

            def _run_inflight_coach() -> None:
                st_c, res_c = srv.request_json(
                    "POST", f"/api/parts/{pt1}/coach", {"draft_text": draft}
                )
                inflight_box["status"] = st_c
                inflight_box["body"] = res_c

            worker = threading.Thread(target=_run_inflight_coach, daemon=True)
            worker.start()
            self.assertTrue(llm_entered.wait(timeout=5.0))

            inflight_seq = srv.app.db.get_part_coach_seq(pt1)
            self.assertEqual(inflight_seq, 3)
            self.assertFalse(
                srv.app.db.is_coach_seq_stale(
                    pt1,
                    inflight_seq,
                    had_nonempty_draft=True,
                    expected_draft_text=draft,
                    expected_job=job_text,
                )
            )

            # Move pt1 across paragraphs p1 -> p2 while old-paragraph coaching is mid-flight
            st_mv, moved = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p2, "position": 0},
            )
            self.assertEqual(st_mv, 200)
            self.assertTrue(moved["moved_across_paragraphs"])
            self.assertEqual(moved["coach_seq"], inflight_seq + 1)

            # Both is_coach_seq_stale() and direct save_coach_result() reject inflight_seq as stale
            self.assertTrue(
                srv.app.db.is_coach_seq_stale(
                    pt1,
                    inflight_seq,
                    had_nonempty_draft=True,
                    expected_draft_text=draft,
                    expected_job=job_text,
                )
            )
            became_stale_direct, part_after_direct = srv.app.db.save_coach_result(
                pt1,
                inflight_seq,
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Direct stale write attempt."],
                    "what_else_to_write": [],
                    "sentence_note": "Must not persist.",
                },
                had_nonempty_draft=True,
                expected_draft_text=draft,
                expected_job=job_text,
            )
            self.assertTrue(became_stale_direct)
            self.assertEqual(
                part_after_direct["coach_feedback"]["fulfilled"],
                ["Initial p1 coaching baseline."],
            )

            # Let the in-flight HTTP coach request finish and verify it is rejected without overwriting
            allow_llm_finish.set()
            worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(inflight_box["status"], 200)
            inflight_res = inflight_box["body"]
            self.assertTrue(inflight_res["stale"])
            self.assertEqual(inflight_res["seq"], inflight_seq)
            self.assertEqual(inflight_res["part"]["paragraph_id"], p2)
            self.assertEqual(inflight_res["part"]["coach_seq"], inflight_seq + 1)
            self.assertEqual(
                inflight_res["part"]["coach_feedback"]["fulfilled"],
                ["Initial p1 coaching baseline."],
            )
            self.assertEqual(inflight_res["paragraph_rollup"]["satisfied_parts"], 0)

    def test_inflight_evaluate_part_moved_midflight_persists_pre_call_hash_and_stays_dirty_in_preview(
        self,
    ) -> None:
        with MockLibraryServer() as mock_lib, MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm, mock_lib)
            ids = _seed_two_section_paper(srv)
            pid, p1, p3, pt1 = ids["paper_id"], ids["p1"], ids["p3"], ids["pt1"]

            # p1 has no paragraph-scoped readings; p3 has a paragraph-scoped reading that alters cascaded grade hash
            st, _ = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paragraph",
                    "scope_id": p3,
                    "doc_id": "maudlin-1988",
                    "kind": "pages",
                    "start_page": 5,
                    "end_page": 5,
                    "pull": True,
                },
            )
            self.assertEqual(st, 201)

            st, patched_pt1 = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {"draft_text": "Spacetime points are individuated prior to dynamical metric fields."},
            )
            self.assertEqual(st, 200)
            self.assertEqual(patched_pt1["paragraph_id"], p1)
            pre_call_hash = patched_pt1["current_grade_hash"]
            self.assertTrue(pre_call_hash)

            llm_entered = threading.Event()
            allow_llm_finish = threading.Event()

            def _slow_frontier_grade(pr: str, mo: str, hd: Any, bo: Any) -> str:
                llm_entered.set()
                assert allow_llm_finish.wait(timeout=5.0), "Timed out waiting to finish accuracy grade"
                return json.dumps(
                    {
                        "status": "green",
                        "summary": "Evaluated against pre-move p1 reading context.",
                        "rationale": "No contradicting reading in p1.",
                        "citations": [],
                    }
                )

            mock_llm.responder = _slow_frontier_grade
            eval_box: dict[str, Any] = {}

            def _run_evaluate_part() -> None:
                eval_box["result"] = srv.app.accuracy.evaluate_part(
                    pt1, force=True, trigger_source="manual_part"
                )

            worker = threading.Thread(target=_run_evaluate_part, daemon=True)
            worker.start()
            self.assertTrue(llm_entered.wait(timeout=5.0))

            # Reparent pt1 from p1 -> p3 mid-flight so pt1 inherits p3's reading
            st_mv, moved = srv.request_json(
                "POST",
                f"/api/parts/{pt1}/move",
                {"paragraph_id": p3, "position": 0},
            )
            self.assertEqual(st_mv, 200)
            post_move_hash = moved["current_grade_hash"]
            self.assertNotEqual(post_move_hash, pre_call_hash)

            allow_llm_finish.set()
            worker.join(timeout=5.0)
            self.assertFalse(worker.is_alive())

            eval_res = eval_box["result"]
            self.assertTrue(eval_res["evaluated"])
            self.assertEqual(eval_res["graded_hash"], pre_call_hash)
            self.assertEqual(eval_res["part"]["paragraph_id"], p3)
            self.assertEqual(eval_res["part"]["accuracy_status"], "green")
            self.assertEqual(eval_res["part"]["last_graded_hash"], pre_call_hash)
            self.assertEqual(eval_res["part"]["current_grade_hash"], post_move_hash)
            self.assertTrue(eval_res["part"]["accuracy_stale"])
            self.assertTrue(eval_res["part"]["modified_since_last_grade"])

            # GET /api/papers/{id}/accuracy-preview classifies pt1 as dirty (modified_since_last_grade)
            st_prev, preview = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(st_prev, 200)
            self.assertEqual(preview["cached_count"], 0)
            dirty_by_id = {item["part_id"]: item for item in preview["dirty_parts"]}
            self.assertIn(pt1, dirty_by_id)
            self.assertEqual(dirty_by_id[pt1]["reason"], "modified_since_last_grade")
            self.assertTrue(dirty_by_id[pt1]["modified_since_last_grade"])
            self.assertTrue(dirty_by_id[pt1]["accuracy_stale"])
            self.assertEqual(dirty_by_id[pt1]["last_graded_hash"], pre_call_hash)
            self.assertEqual(dirty_by_id[pt1]["current_grade_hash"], post_move_hash)
            self.assertEqual(dirty_by_id[pt1]["paragraph_id"], p3)

    def test_deleting_emptied_old_source_paragraph_preserves_moved_part_readings_revisions_and_evaluations(
        self,
    ) -> None:
        with MockLibraryServer() as mock_lib, MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm, mock_lib)
            ids = _seed_two_section_paper(srv)
            pid = ids["paper_id"]
            p1, p2 = ids["p1"], ids["p2"]
            pt1, pt2, pt3 = ids["pt1"], ids["pt2"], ids["pt3"]

            # Attach a paragraph-scoped reading on p1 (should be deleted with p1) and part-scoped reading on pt1 (must survive!)
            st, p1_reading = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paragraph",
                    "scope_id": p1,
                    "doc_id": "maudlin-1988",
                    "kind": "pages",
                    "start_page": 5,
                    "end_page": 5,
                    "pull": True,
                },
            )
            self.assertEqual(st, 201)
            st, pt1_reading = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "part",
                    "scope_id": pt1,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(st, 201)

            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {"draft_text": "Spacetime points exist prior to metric fields on M."},
            )
            self.assertEqual(st, 200)
            st, manual_rev = srv.request_json(
                "POST", f"/api/parts/{pt1}/revisions", {"reason": "manual"}
            )
            self.assertEqual(st, 201)

            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "status": "green",
                    "summary": "Verified substantivalist premise.",
                    "rationale": "Supported by Earman & Norton p. 518.",
                    "citations": [{"source": "Earman & Norton 1987", "locator": "p. 518"}],
                }
            )
            st, _ = srv.request_json("POST", f"/api/parts/{pt1}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)

            rev_ids_before = [r["id"] for r in srv.app.db.list_part_revisions(pt1)]
            eval_ids_before = [e["id"] for e in srv.app.db.list_part_evaluations(pt1)]
            self.assertIn(manual_rev["revision"]["id"], rev_ids_before)
            self.assertEqual(len(eval_ids_before), 1)

            # Empty p1 completely by moving pt1 and pt2 into p2
            st, _ = srv.request_json(
                "POST", f"/api/parts/{pt1}/move", {"paragraph_id": p2, "position": 1}
            )
            self.assertEqual(st, 200)
            st, m_last = srv.request_json(
                "POST", f"/api/parts/{pt2}/move", {"paragraph_id": p2, "position": 2}
            )
            self.assertEqual(st, 200)
            self.assertEqual(m_last["source_paragraph_rollup"]["total_parts"], 0)

            # Delete emptied source paragraph p1
            st_del, del_res = srv.request_json("DELETE", f"/api/paragraphs/{p1}")
            self.assertEqual(st_del, 200)
            self.assertTrue(del_res["deleted"])

            st_gone, _ = srv.request_json("GET", f"/api/paragraphs/{p1}/rollup")
            self.assertEqual(st_gone, 404)

            # Moved pt1, its part-scoped reading, revisions, and evaluations all survive intact
            st_pt, pt1_after = srv.request_json("GET", f"/api/parts/{pt1}")
            self.assertEqual(st_pt, 200)
            self.assertEqual(pt1_after["paragraph_id"], p2)
            self.assertEqual(
                pt1_after["draft_text"],
                "Spacetime points exist prior to metric fields on M.",
            )
            self.assertEqual(pt1_after["accuracy_status"], "green")

            st_r_all, all_readings = srv.request_json("GET", f"/api/papers/{pid}/readings")
            self.assertEqual(st_r_all, 200)
            reading_ids_remaining = {r["id"] for r in all_readings["readings"]}
            self.assertNotIn(p1_reading["id"], reading_ids_remaining)
            self.assertIn(pt1_reading["id"], reading_ids_remaining)

            st_r_pt, pt1_cascaded = srv.request_json(
                "GET", f"/api/papers/{pid}/readings?part_id={pt1}"
            )
            self.assertEqual(st_r_pt, 200)
            self.assertEqual([r["id"] for r in pt1_cascaded["readings"]], [pt1_reading["id"]])

            st_revs, revs_after = srv.request_json("GET", f"/api/parts/{pt1}/revisions")
            self.assertEqual(st_revs, 200)
            self.assertEqual([r["id"] for r in revs_after["revisions"]], rev_ids_before)

            st_evals, evals_after = srv.request_json("GET", f"/api/parts/{pt1}/evaluations")
            self.assertEqual(st_evals, 200)
            self.assertEqual([e["id"] for e in evals_after["evaluations"]], eval_ids_before)

            by_para = self._assert_contiguous_part_positions(srv, pid)
            self.assertNotIn(p1, by_para)
            self.assertEqual(by_para[p2], [pt3, pt1, pt2])


class PaperDuplicationTests(unittest.TestCase):
    def test_duplicate_paper_deep_clones_all_tiers_four_reading_scopes_history_and_hash_parity(
        self,
    ) -> None:
        with MockLibraryServer() as mock_lib, MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm, mock_lib)
            ids = _seed_two_section_paper(srv, title="Substantivalism & Modality")
            pid = ids["paper_id"]
            s1, p1, p2 = ids["s1"], ids["p1"], ids["p2"]
            pt1, pt2, pt3, pt4 = ids["pt1"], ids["pt2"], ids["pt3"], ids["pt4"]

            # Attach readings across all 4 scopes (paper, section, paragraph, part)
            scope_specs = [
                ("paper", pid, "earman-norton-1987", 12),
                ("section", s1, "earman-norton-1987", 13),
                ("paragraph", p1, "maudlin-1988", 5),
                ("part", pt1, "earman-norton-1987", 12),
            ]
            src_readings_by_scope: dict[str, int] = {}
            for scope_type, scope_id, doc_id, page in scope_specs:
                st, r_obj = srv.request_json(
                    "POST",
                    f"/api/papers/{pid}/readings",
                    {
                        "scope_type": scope_type,
                        "scope_id": scope_id,
                        "doc_id": doc_id,
                        "kind": "pages",
                        "start_page": page,
                        "end_page": page,
                        "pull": True,
                    },
                )
                self.assertEqual(st, 201)
                src_readings_by_scope[scope_type] = int(r_obj["id"])

            # Also insert a dangling orphaned reading directly in SQLite to verify orphan-safe duplication
            with srv.app.db.write_tx() as conn:
                conn.execute(
                    """
                    INSERT INTO readings (
                        paper_id, scope_type, scope_id, doc_id, doc_title,
                        kind, locator, query_params, content_text, fetched_at
                    ) VALUES (?, 'part', 999999, 'orphan-doc', 'Orphan', 'pages', 'p. 1', '{}', 'Orphan text', '2026-01-01T00:00:00Z')
                    """,
                    (pid,),
                )

            # Draft pt1 (with verbatim quote), pt2, and pt3; leave pt4 empty
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {
                    "draft_text": (
                        'Earman and Norton state "Leibniz Equivalence: Diffeomorphic models represent the same physical situation." '
                        "Bare point substantivalism denies this equivalence."
                    )
                },
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt2}",
                {"draft_text": "Denying Leibniz Equivalence splits models inside the hole."},
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt3}",
                {"draft_text": "Let d be an active smooth hole diffeomorphism supported on H."},
            )
            self.assertEqual(st, 200)

            # Coach pt1 & pt2 to satisfied, save a manual revision on pt1, and synthesize fresh rollup on p1
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Job fulfilled."],
                    "what_else_to_write": [],
                    "sentence_note": "Within 1-3 sentence target.",
                }
            )
            for target_pt in (pt1, pt2):
                draft_now = srv.app.db.get_part(target_pt)["draft_text"]
                st, _ = srv.request_json(
                    "POST", f"/api/parts/{target_pt}/coach", {"draft_text": draft_now, "seq": 2}
                )
                self.assertEqual(st, 200)

            st, _ = srv.request_json("POST", f"/api/parts/{pt1}/revisions", {"reason": "manual"})
            self.assertEqual(st, 201)

            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "rollup_state": "satisfied",
                    "summary": "Paragraph 1 satisfies its definitional job.",
                    "fulfilled_aspects": ["Defined substantivalism and Leibniz Equivalence."],
                    "remaining_gaps": [],
                    "coherence_note": "Tight two-part opening.",
                }
            )
            st, p1_rollup_res = srv.request_json(
                "POST", f"/api/paragraphs/{p1}/rollup", {"use_ai": True, "force": True}
            )
            self.assertEqual(st, 200)
            self.assertFalse(p1_rollup_res["rollup_stale"])

            # Grade pt1 GREEN and pt2 YELLOW; leave pt3 ungraded and pt4 empty; then edit pt2 so pt2 is modified_since_last_grade
            verdicts = iter(
                [
                    {
                        "status": "green",
                        "summary": "Exact Earman & Norton framing.",
                        "rationale": "Quote and exposition align.",
                        "citations": [{"source": "Earman & Norton 1987", "locator": "p. 518"}],
                    },
                    {
                        "status": "yellow",
                        "summary": "Specify interior support of hole diffeomorphism.",
                        "rationale": "Minor qualification needed.",
                        "citations": [],
                    },
                ]
            )
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(next(verdicts))
            st, _ = srv.request_json("POST", f"/api/parts/{pt1}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)
            st, _ = srv.request_json("POST", f"/api/parts/{pt2}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt2}",
                {"draft_text": "Denying Leibniz Equivalence splits future metric solutions inside H."},
            )
            self.assertEqual(st, 200)

            st, src_tree = srv.request_json("GET", f"/api/papers/{pid}")
            self.assertEqual(st, 200)
            st, src_preview = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(st, 200)

            # Duplicate the paper with default title ("<title> (Copy)")
            st_dup, cloned = srv.request_json("POST", f"/api/papers/{pid}/duplicate", {})
            self.assertEqual(st_dup, 201)
            clone_id = int(cloned["id"])
            self.assertNotEqual(clone_id, pid)
            self.assertEqual(cloned["source_paper_id"], pid)
            self.assertEqual(cloned["title"], "Substantivalism & Modality (Copy)")
            self.assertEqual(cloned["thesis"], src_tree["thesis"])
            self.assertEqual(cloned["author"], src_tree["author"])

            # Verify disjoint IDs across all sections, paragraphs, parts, and readings
            src_sec_ids = [s["id"] for s in src_tree["sections"]]
            clone_sec_ids = [s["id"] for s in cloned["sections"]]
            self.assertEqual(len(clone_sec_ids), 2)
            self.assertTrue(set(src_sec_ids).isdisjoint(clone_sec_ids))

            clone_s1 = cloned["sections"][0]
            clone_s2 = cloned["sections"][1]
            clone_p1 = clone_s1["paragraphs"][0]
            clone_p2 = clone_s1["paragraphs"][1]
            clone_p3 = clone_s2["paragraphs"][0]
            self.assertTrue(
                {p1, p2, ids["p3"]}.isdisjoint({clone_p1["id"], clone_p2["id"], clone_p3["id"]})
            )

            clone_pt1 = clone_p1["parts"][0]
            clone_pt2 = clone_p1["parts"][1]
            clone_pt3 = clone_p2["parts"][0]
            clone_pt4 = clone_p3["parts"][0]
            self.assertTrue(
                {pt1, pt2, pt3, pt4}.isdisjoint(
                    {clone_pt1["id"], clone_pt2["id"], clone_pt3["id"], clone_pt4["id"]}
                )
            )

            # Verify readings across all 4 scopes were cloned with remapped scope_ids (and orphan skipped!)
            self.assertEqual(len(cloned["readings"]), 4)
            self.assertTrue(
                set(src_readings_by_scope.values()).isdisjoint({r["id"] for r in cloned["readings"]})
            )
            remapped_scopes = {(r["scope_type"], r["scope_id"]) for r in cloned["readings"]}
            self.assertEqual(
                remapped_scopes,
                {
                    ("paper", clone_id),
                    ("section", clone_s1["id"]),
                    ("paragraph", clone_p1["id"]),
                    ("part", clone_pt1["id"]),
                },
            )
            for r in cloned["readings"]:
                self.assertEqual(r["paper_id"], clone_id)

            # Verify Part fields, coach_seq=0 reset, quote verifications, evaluations, and revisions
            self.assertEqual(clone_pt1["coach_seq"], 0)
            self.assertEqual(clone_pt1["accuracy_status"], "green")
            self.assertEqual(clone_pt1["quote_verifications"][0]["best_match"], "exact")
            self.assertIsNotNone(clone_pt1["quote_verified_at"])

            st, clone_pt1_evals = srv.request_json(
                "GET", f"/api/parts/{clone_pt1['id']}/evaluations"
            )
            self.assertEqual(st, 200)
            self.assertEqual(len(clone_pt1_evals["evaluations"]), 1)
            self.assertEqual(clone_pt1_evals["evaluations"][0]["paper_id"], clone_id)
            self.assertEqual(clone_pt1_evals["evaluations"][0]["part_id"], clone_pt1["id"])

            st, clone_pt1_revs = srv.request_json(
                "GET", f"/api/parts/{clone_pt1['id']}/revisions"
            )
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(clone_pt1_revs["revisions"]), 2)
            for rev in clone_pt1_revs["revisions"]:
                self.assertEqual(rev["paper_id"], clone_id)
                self.assertEqual(rev["part_id"], clone_pt1["id"])

            # Verify exact hash freshness parity on both parts and paragraph rollups!
            src_p1_obj = src_tree["sections"][0]["paragraphs"][0]
            self.assertEqual(clone_p1["rollup_feedback"], src_p1_obj["rollup_feedback"])
            self.assertEqual(clone_p1["rollup_hash"], src_p1_obj["rollup_hash"])
            self.assertEqual(clone_p1["rollup_stale"], src_p1_obj["rollup_stale"])

            src_pt1_obj = src_p1_obj["parts"][0]
            src_pt2_obj = src_p1_obj["parts"][1]
            self.assertEqual(clone_pt1["current_grade_hash"], src_pt1_obj["current_grade_hash"])
            self.assertEqual(clone_pt1["last_graded_hash"], src_pt1_obj["last_graded_hash"])
            self.assertFalse(clone_pt1["accuracy_stale"])
            self.assertFalse(clone_pt1["modified_since_last_grade"])

            self.assertTrue(clone_pt2["accuracy_stale"])
            self.assertTrue(clone_pt2["modified_since_last_grade"])

            st, clone_preview = srv.request_json("GET", f"/api/papers/{clone_id}/accuracy-preview")
            self.assertEqual(st, 200)
            self.assertEqual(clone_preview["counts"], src_preview["counts"])
            self.assertEqual(clone_preview["status_counts"], src_preview["status_counts"])

    def test_duplicate_paper_isolation_custom_title_empty_paper_and_error_contracts(self) -> None:
        with MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            _configure_mock_llm_and_library(srv, mock_llm)
            ids = _seed_two_section_paper(srv, title="Original Paper")
            pid, pt1 = ids["paper_id"], ids["pt1"]

            st, _ = srv.request_json(
                "PATCH", f"/api/parts/{pt1}", {"draft_text": "Original preserved sentence."}
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": pid,
                    "doc_id": "earman-1989",
                    "doc_title": "Earman 1989",
                    "kind": "pages",
                    "locator": "p. 175",
                    "content_text": "Source reading excerpt.",
                    "pull": False,
                },
            )
            self.assertEqual(st, 201)
            st, _ = srv.request_json("POST", f"/api/parts/{pt1}/revisions", {"reason": "manual"})
            self.assertEqual(st, 201)
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {
                    "status": "green",
                    "summary": "Verified.",
                    "rationale": "Clean.",
                    "citations": [],
                }
            )
            st, _ = srv.request_json("POST", f"/api/parts/{pt1}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)

            # 1. Custom trimmed title
            st, clone_a = srv.request_json(
                "POST",
                f"/api/papers/{pid}/duplicate",
                {"title": "  Experimental Restructuring Branch  "},
            )
            self.assertEqual(st, 201)
            self.assertEqual(clone_a["title"], "Experimental Restructuring Branch")
            clone_a_id = int(clone_a["id"])
            clone_a_pt1 = clone_a["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            # Mutate clone_a heavily and delete clone_a; verify source paper is 100% untouched
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{clone_a_pt1}",
                {"draft_text": "Heavily mutated experimental draft.", "job": "Mutated job"},
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "DELETE", f"/api/readings/{clone_a['readings'][0]['id']}"
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "DELETE", f"/api/sections/{clone_a['sections'][1]['id']}"
            )
            self.assertEqual(st, 200)

            st, src_still = srv.request_json("GET", f"/api/papers/{pid}")
            self.assertEqual(st, 200)
            self.assertEqual(len(src_still["sections"]), 2)
            self.assertEqual(len(src_still["readings"]), 1)
            self.assertEqual(
                src_still["sections"][0]["paragraphs"][0]["parts"][0]["draft_text"],
                "Original preserved sentence.",
            )

            # Delete clone_a -> zero leftover clone_a rows in SQLite, source intact
            st, _ = srv.request_json("DELETE", f"/api/papers/{clone_a_id}")
            self.assertEqual(st, 200)
            with srv.app.db.read_conn() as conn:
                for tbl in ("readings", "evaluation_runs", "part_revisions", "sections"):
                    cnt = conn.execute(
                        f"SELECT COUNT(*) FROM {tbl} WHERE paper_id = ?", (clone_a_id,)
                    ).fetchone()[0]
                    self.assertEqual(cnt, 0, f"Dangling rows in {tbl} after deleting clone")

            self.assertEqual(len(srv.app.db.list_part_evaluations(pt1)), 1)
            self.assertGreaterEqual(len(srv.app.db.list_part_revisions(pt1)), 1)

            # Create clone_b, then delete ORIGINAL paper -> clone_b survives completely intact!
            st, clone_b = srv.request_json("POST", f"/api/papers/{pid}/duplicate", {})
            self.assertEqual(st, 201)
            clone_b_id = int(clone_b["id"])
            clone_b_pt1 = clone_b["sections"][0]["paragraphs"][0]["parts"][0]["id"]
            st, _ = srv.request_json("DELETE", f"/api/papers/{pid}")
            self.assertEqual(st, 200)

            st, clone_b_fetched = srv.request_json("GET", f"/api/papers/{clone_b_id}")
            self.assertEqual(st, 200)
            self.assertEqual(len(clone_b_fetched["sections"]), 2)
            self.assertEqual(len(clone_b_fetched["readings"]), 1)
            self.assertEqual(len(srv.app.db.list_part_evaluations(clone_b_pt1)), 1)
            self.assertGreaterEqual(len(srv.app.db.list_part_revisions(clone_b_pt1)), 1)

            # 2. Empty paper (0 sections, 0 readings) duplicates cleanly
            st, empty_p = srv.request_json(
                "POST",
                "/api/papers",
                {"title": "Bare Shell", "thesis": "", "author": "", "init_structure": False},
            )
            self.assertEqual(st, 201)
            st, empty_clone = srv.request_json(
                "POST", f"/api/papers/{empty_p['id']}/duplicate", {}
            )
            self.assertEqual(st, 201)
            self.assertEqual(empty_clone["title"], "Bare Shell (Copy)")
            self.assertEqual(empty_clone["sections"], [])
            self.assertEqual(empty_clone["readings"], [])
            self.assertEqual(empty_clone["part_count"], 0)

            # 3. Validation & error contracts: blank title -> 400, non-string title -> 400, 404, 405
            for bad_title in ("", "   \n\t  ", 12345):
                st_bad, _ = srv.request_json(
                    "POST",
                    f"/api/papers/{clone_b_id}/duplicate",
                    {"title": bad_title},
                )
                self.assertEqual(st_bad, 400)

            st_404, _ = srv.request_json("POST", "/api/papers/999999/duplicate", {})
            self.assertEqual(st_404, 404)

            st_405, _ = srv.request_json("GET", f"/api/papers/{clone_b_id}/duplicate")
            self.assertEqual(st_405, 405)

    def test_duplicate_paper_with_empty_sections_and_empty_paragraphs(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            st, sparse = srv.request_json(
                "POST",
                "/api/papers",
                {
                    "title": "Sparse Structural Outline",
                    "thesis": "Testing empty sections and empty paragraphs.",
                    "author": "H. Weyl",
                    "init_structure": False,
                },
            )
            self.assertEqual(st, 201)
            sparse_id = int(sparse["id"])

            # Section 1: completely empty section (0 paragraphs) + section-scoped reading
            st, empty_sec = srv.request_json(
                "POST",
                f"/api/papers/{sparse_id}/sections",
                {
                    "title": "1. Section Without Paragraphs",
                    "job": "Placeholder section shell.",
                    "init_children": False,
                },
            )
            self.assertEqual(st, 201)
            st, sec_reading = srv.request_json(
                "POST",
                f"/api/papers/{sparse_id}/readings",
                {
                    "scope_type": "section",
                    "scope_id": empty_sec["id"],
                    "doc_id": "earman-1989",
                    "doc_title": "Earman 1989",
                    "kind": "pages",
                    "locator": "p. 10",
                    "content_text": "Section-level reading on empty section.",
                    "pull": False,
                },
            )
            self.assertEqual(st, 201)

            # Section 2: contains two empty paragraphs (0 parts each) + paragraph-scoped reading
            st, sec_empty_paras = srv.request_json(
                "POST",
                f"/api/papers/{sparse_id}/sections",
                {
                    "title": "2. Section With Empty Paragraphs",
                    "job": "Hold empty paragraph shells.",
                    "init_children": False,
                },
            )
            self.assertEqual(st, 201)
            st, empty_para_1 = srv.request_json(
                "POST",
                f"/api/sections/{sec_empty_paras['id']}/paragraphs",
                {"job": "First empty paragraph.", "init_children": False},
            )
            self.assertEqual(st, 201)
            st, empty_para_2 = srv.request_json(
                "POST",
                f"/api/sections/{sec_empty_paras['id']}/paragraphs",
                {"job": "Second empty paragraph.", "init_children": False},
            )
            self.assertEqual(st, 201)
            st, para_reading = srv.request_json(
                "POST",
                f"/api/papers/{sparse_id}/readings",
                {
                    "scope_type": "paragraph",
                    "scope_id": empty_para_1["id"],
                    "doc_id": "maudlin-1988",
                    "doc_title": "Maudlin 1988",
                    "kind": "pages",
                    "locator": "p. 86",
                    "content_text": "Paragraph-level reading on empty paragraph.",
                    "pull": False,
                },
            )
            self.assertEqual(st, 201)

            # Duplicate over HTTP POST /api/papers/{id}/duplicate (and direct db.duplicate_paper)
            st_dup, cloned = srv.request_json(
                "POST", f"/api/papers/{sparse_id}/duplicate", {}
            )
            self.assertEqual(st_dup, 201)
            self.assertEqual(cloned["title"], "Sparse Structural Outline (Copy)")
            self.assertEqual(cloned["source_paper_id"], sparse_id)
            self.assertEqual(cloned["part_count"], 0)
            self.assertEqual(len(cloned["sections"]), 2)

            c_sec1, c_sec2 = cloned["sections"]
            self.assertNotEqual(c_sec1["id"], empty_sec["id"])
            self.assertEqual(c_sec1["paragraphs"], [])

            self.assertNotEqual(c_sec2["id"], sec_empty_paras["id"])
            self.assertEqual(len(c_sec2["paragraphs"]), 2)
            c_p1, c_p2 = c_sec2["paragraphs"]
            self.assertTrue(
                {empty_para_1["id"], empty_para_2["id"]}.isdisjoint({c_p1["id"], c_p2["id"]})
            )
            for cp in (c_p1, c_p2):
                self.assertEqual(cp["parts"], [])
                self.assertEqual(cp["job_rollup"]["total_parts"], 0)
                self.assertEqual(cp["job_rollup"]["status"], "not_started")

            self.assertEqual(len(cloned["readings"]), 2)
            self.assertTrue(
                {sec_reading["id"], para_reading["id"]}.isdisjoint(
                    {r["id"] for r in cloned["readings"]}
                )
            )
            self.assertEqual(
                {(r["scope_type"], r["scope_id"]) for r in cloned["readings"]},
                {("section", c_sec1["id"]), ("paragraph", c_p1["id"])},
            )

            direct_clone = srv.app.db.duplicate_paper(sparse_id, title="Direct DB Sparse Copy")
            self.assertEqual(direct_clone["title"], "Direct DB Sparse Copy")
            self.assertEqual(len(direct_clone["sections"]), 2)
            self.assertEqual(direct_clone["sections"][0]["paragraphs"], [])
            self.assertEqual(len(direct_clone["sections"][1]["paragraphs"]), 2)


class AccuracySweepPreviewTests(unittest.TestCase):
    def test_accuracy_preview_zero_side_effects_disjoint_partition_and_exact_sweep_parity(
        self,
    ) -> None:
        with MockLibraryServer() as mock_lib, MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            ids = _seed_two_section_paper(srv)
            pid = ids["paper_id"]
            pt1, pt2, pt3, pt4 = ids["pt1"], ids["pt2"], ids["pt3"], ids["pt4"]

            # Preview works with 200 and zero LLM calls even before any frontier key is configured
            st_unconf, prev_unconf = srv.request_json(
                "GET", f"/api/papers/{pid}/accuracy-preview"
            )
            self.assertEqual(st_unconf, 200)
            self.assertFalse(prev_unconf["frontier"]["configured"])
            self.assertEqual(prev_unconf["empty_count"], 4)
            self.assertEqual(prev_unconf["dirty_count"], 0)
            self.assertEqual(prev_unconf["cached_count"], 0)

            # Configure mock LLM & Library
            _configure_mock_llm_and_library(srv, mock_llm, mock_lib)

            # Set up 4 distinct Part states:
            # - pt1: graded GREEN, untouched -> cached ("unchanged_hash")
            # - pt2: graded YELLOW, then draft edited -> dirty ("modified_since_last_grade")
            # - pt3: drafted, never graded -> dirty ("never_graded")
            # - pt4: whitespace/empty -> empty ("empty_draft")
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {"draft_text": "Manifold substantivalism posits bare spacetime points."},
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt2}",
                {"draft_text": "Leibniz Equivalence identifies isometric diffeomorphs."},
            )
            self.assertEqual(st, 200)

            verdicts = iter(
                [
                    {"status": "green", "summary": "Solid.", "rationale": "Exact.", "citations": []},
                    {"status": "yellow", "summary": "Clarify.", "rationale": "Check.", "citations": []},
                ]
            )
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(next(verdicts))
            st, _ = srv.request_json("POST", f"/api/parts/{pt1}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)
            st, _ = srv.request_json("POST", f"/api/parts/{pt2}/accuracy-check", {"force": True})
            self.assertEqual(st, 200)

            # Modify pt2 after grading and draft pt3 without grading
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt2}",
                {"draft_text": "Leibniz Equivalence identifies diffeomorphic Lorentzian models."},
            )
            self.assertEqual(st, 200)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt3}",
                {"draft_text": "Hole diffeomorphism d equals identity outside compact region H."},
            )
            self.assertEqual(st, 200)

            # Snapshot LLM calls, MCP calls, paper updated_at, evaluations, and revisions before preview
            llm_calls_before = len(mock_llm.requests)
            mcp_calls_before = len(mock_lib.mcp_calls)
            paper_updated_before = srv.app.db.get_paper_tree(pid)["updated_at"]
            pt2_revs_before = len(srv.app.db.list_part_revisions(pt2))

            st, preview = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(st, 200)

            # Zero LLM, zero MCP, and zero DB write side effects
            self.assertEqual(len(mock_llm.requests), llm_calls_before)
            self.assertEqual(len(mock_lib.mcp_calls), mcp_calls_before)
            self.assertEqual(srv.app.db.get_paper_tree(pid)["updated_at"], paper_updated_before)
            self.assertEqual(len(srv.app.db.list_part_revisions(pt2)), pt2_revs_before)

            # Disjoint 3-way partition & count invariants
            dirty_ids = [p["part_id"] for p in preview["dirty_parts"]]
            cached_ids = [p["part_id"] for p in preview["cached_parts"]]
            empty_ids = [p["part_id"] for p in preview["empty_parts"]]
            self.assertEqual(dirty_ids, [pt2, pt3])
            self.assertEqual(cached_ids, [pt1])
            self.assertEqual(empty_ids, [pt4])
            self.assertEqual(
                set(dirty_ids) | set(cached_ids) | set(empty_ids),
                {pt1, pt2, pt3, pt4},
            )
            self.assertEqual(len(dirty_ids) + len(cached_ids) + len(empty_ids), 4)

            dirty_by_id = {p["part_id"]: p for p in preview["dirty_parts"]}
            self.assertEqual(dirty_by_id[pt2]["reason"], "modified_since_last_grade")
            self.assertTrue(dirty_by_id[pt2]["modified_since_last_grade"])
            self.assertEqual(dirty_by_id[pt3]["reason"], "never_graded")
            self.assertFalse(dirty_by_id[pt3]["modified_since_last_grade"])
            self.assertEqual(preview["cached_parts"][0]["reason"], "unchanged_hash")
            self.assertEqual(preview["empty_parts"][0]["reason"], "empty_draft")

            self.assertEqual(preview["total_parts"], 4)
            self.assertEqual(preview["drafted_parts"], 3)
            self.assertEqual(preview["dirty_count"], 2)
            self.assertEqual(preview["cached_count"], 1)
            self.assertEqual(preview["empty_count"], 1)
            self.assertEqual(preview["modified_since_grade_count"], 1)
            self.assertEqual(preview["modified_since_last_grade_count"], 1)
            self.assertEqual(preview["never_graded_count"], 1)
            self.assertEqual(preview["will_grade_incremental"], 2)
            self.assertEqual(preview["will_grade_force"], 3)
            self.assertEqual(preview["would_grade_default_count"], 2)
            self.assertEqual(preview["would_grade_force_count"], 3)
            self.assertTrue(preview["frontier_configured"])
            for bucket in (preview["dirty_parts"], preview["cached_parts"], preview["empty_parts"]):
                for item in bucket:
                    self.assertEqual(item["id"], item["part_id"])
            self.assertEqual(
                preview["counts"],
                {
                    "total": 4,
                    "drafted": 3,
                    "dirty": 2,
                    "cached": 1,
                    "empty": 1,
                    "modified_since_last_grade": 1,
                    "never_graded": 1,
                    "would_grade_default": 2,
                    "would_grade_force": 3,
                },
            )
            self.assertEqual(
                preview["status_counts"],
                {"green": 1, "yellow": 1, "red": 0, "ungraded": 2},
            )
            self.assertTrue(preview["frontier"]["configured"])
            self.assertIn("enabled", preview["scheduler"])

            # Exact parity against sweep_paper(force=False)
            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {"status": "green", "summary": "Updated grade.", "rationale": "OK.", "citations": []}
            )
            llm_before_default_sweep = len(mock_llm.requests)
            st, default_sweep = srv.request_json(
                "POST", f"/api/papers/{pid}/accuracy-sweep", {"force": False}
            )
            self.assertEqual(st, 200)
            self.assertEqual(default_sweep["evaluated_count"], preview["would_grade_default_count"])
            self.assertEqual(default_sweep["skipped_unchanged_count"], preview["cached_count"])
            self.assertEqual(default_sweep["skipped_empty_count"], preview["empty_count"])
            self.assertEqual(len(mock_llm.requests) - llm_before_default_sweep, 2)
            evaluated_default_ids = [p["id"] for p in default_sweep["parts"]]
            self.assertEqual(evaluated_default_ids, dirty_ids)

            # Post-sweep preview reports 0 dirty and 3 cached
            st, post_preview = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(st, 200)
            self.assertEqual(post_preview["dirty_count"], 0)
            self.assertEqual(post_preview["cached_count"], 3)
            self.assertEqual(post_preview["would_grade_default_count"], 0)
            self.assertEqual(post_preview["would_grade_force_count"], 3)

            # Dirty 1 part, then verify exact parity against sweep_paper(force=True)
            st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{pt1}",
                {"draft_text": "Manifold substantivalism posits bare points independent of metric g."},
            )
            self.assertEqual(st, 200)
            st, pre_force_preview = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(st, 200)
            self.assertEqual(pre_force_preview["dirty_count"], 1)
            self.assertEqual(pre_force_preview["cached_count"], 2)
            self.assertEqual(pre_force_preview["would_grade_force_count"], 3)

            llm_before_force_sweep = len(mock_llm.requests)
            st, force_sweep = srv.request_json(
                "POST", f"/api/papers/{pid}/accuracy-sweep", {"force": True}
            )
            self.assertEqual(st, 200)
            self.assertEqual(
                force_sweep["evaluated_count"], pre_force_preview["would_grade_force_count"]
            )
            self.assertEqual(force_sweep["skipped_unchanged_count"], 0)
            self.assertEqual(force_sweep["skipped_empty_count"], pre_force_preview["empty_count"])
            self.assertEqual([p["id"] for p in force_sweep["parts"]], [pt1, pt2, pt3])
            self.assertEqual(len(mock_llm.requests) - llm_before_force_sweep, 3)

    def test_accuracy_preview_sensitivity_to_draft_job_reading_move_clear_and_zero_secret_leakage(
        self,
    ) -> None:
        openai_secret = "sk-openai-super-secret-dont-leak-1111"
        gemini_secret = "AIza-gemini-super-secret-dont-leak-2222"
        anthropic_secret = "sk-ant-super-secret-dont-leak-3333"
        bearer_secret = "direct-override-token-xyz"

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
                    "api_keys": {
                        "openai": openai_secret,
                        "gemini": gemini_secret,
                        "anthropic": anthropic_secret,
                    },
                    "library_url": mock_lib.base_url,
                    "library_password": mock_lib.password,
                    "library_bearer_token": bearer_secret,
                },
            )
            self.assertEqual(st, 200)

            ids = _seed_two_section_paper(srv)
            pid = ids["paper_id"]
            p1, p2, p3 = ids["p1"], ids["p2"], ids["p3"]
            pt1, pt2, pt3, pt4 = ids["pt1"], ids["pt2"], ids["pt3"], ids["pt4"]

            orig_pt1_draft = "Spacetime points exist independently of metric fields."
            for pt_id, draft in (
                (pt1, orig_pt1_draft),
                (pt2, "Leibniz Equivalence equates diffeomorphic models."),
                (pt3, "Hole diffeomorphisms permute interior points smoothly."),
                (pt4, "Metric essentialism binds metric relations to point identity."),
            ):
                st, _ = srv.request_json("PATCH", f"/api/parts/{pt_id}", {"draft_text": draft})
                self.assertEqual(st, 200)

            mock_llm.responder = lambda pr, mo, hd, bo: json.dumps(
                {"status": "green", "summary": "Clean.", "rationale": "Verified.", "citations": []}
            )
            st, _ = srv.request_json("POST", f"/api/papers/{pid}/accuracy-sweep", {"force": True})
            self.assertEqual(st, 200)

            st, base_prev = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(st, 200)
            self.assertEqual(base_prev["dirty_count"], 0)
            self.assertEqual(base_prev["cached_count"], 4)

            # 1. Zero secret leakage check on preview JSON
            serialized = json.dumps(base_prev)
            for secret_val in (
                openai_secret,
                gemini_secret,
                anthropic_secret,
                mock_lib.password,
                bearer_secret,
                "••••••••",
            ):
                self.assertNotIn(secret_val, serialized)
            self.assertEqual(
                set(base_prev["frontier"].keys()),
                {"provider", "model", "configured"},
            )

            # 2. Sensitivity to draft edit (and reversion to exact graded draft)
            st, _ = srv.request_json(
                "PATCH", f"/api/parts/{pt1}", {"draft_text": "Edited spacetime points draft."}
            )
            self.assertEqual(st, 200)
            _, prev_draft = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual([p["part_id"] for p in prev_draft["dirty_parts"]], [pt1])
            self.assertEqual(prev_draft["dirty_parts"][0]["reason"], "modified_since_last_grade")

            st, _ = srv.request_json(
                "PATCH", f"/api/parts/{pt1}", {"draft_text": orig_pt1_draft}
            )
            self.assertEqual(st, 200)
            _, prev_reverted = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual(prev_reverted["dirty_count"], 0)

            # 3. Sensitivity to Part job edit
            st, _ = srv.request_json(
                "PATCH", f"/api/parts/{pt2}", {"job": "Sharpened contrast with Leibniz Equivalence."}
            )
            self.assertEqual(st, 200)
            _, prev_job = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual([p["part_id"] for p in prev_job["dirty_parts"]], [pt2])
            self.assertEqual(prev_job["dirty_parts"][0]["reason"], "modified_since_last_grade")

            # 4. Sensitivity to attaching a paragraph-scoped reading on p2 (affects pt3)
            st, p2_reading = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paragraph",
                    "scope_id": p2,
                    "doc_id": "earman-norton-1987",
                    "doc_title": "Earman & Norton 1987",
                    "kind": "pages",
                    "locator": "p. 518",
                    "content_text": "Diffeomorphic models represent the same physical situation.",
                    "pull": False,
                },
            )
            self.assertEqual(st, 201)
            _, prev_reading = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual([p["part_id"] for p in prev_reading["dirty_parts"]], [pt2, pt3])

            # 5. Sensitivity to cross-paragraph move: move cached pt4 from p3 into p2 (gains p2_reading!)
            st, _ = srv.request_json(
                "POST", f"/api/parts/{pt4}/move", {"paragraph_id": p2, "position": 1}
            )
            self.assertEqual(st, 200)
            _, prev_moved = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual([p["part_id"] for p in prev_moved["dirty_parts"]], [pt2, pt3, pt4])
            self.assertTrue(
                all(p["reason"] == "modified_since_last_grade" for p in prev_moved["dirty_parts"])
            )

            # Deleting p2_reading restores pt3 and pt4 back to cached!
            st, _ = srv.request_json("DELETE", f"/api/readings/{p2_reading['id']}")
            self.assertEqual(st, 200)
            _, prev_del_reading = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual([p["part_id"] for p in prev_del_reading["dirty_parts"]], [pt2])

            # 6. Clearing a graded Part's draft moves it to empty_parts; re-drafting classifies as never_graded
            st, cleared = srv.request_json("PATCH", f"/api/parts/{pt1}", {"draft_text": "   "})
            self.assertEqual(st, 200)
            self.assertEqual(cleared["accuracy_status"], "ungraded")
            self.assertFalse(cleared["modified_since_last_grade"])
            _, prev_cleared = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            self.assertEqual([p["part_id"] for p in prev_cleared["empty_parts"]], [pt1])

            st, _ = srv.request_json(
                "PATCH", f"/api/parts/{pt1}", {"draft_text": "Freshly rewritten first premise."}
            )
            self.assertEqual(st, 200)
            _, prev_redrafted = srv.request_json("GET", f"/api/papers/{pid}/accuracy-preview")
            reasons_by_id = {p["part_id"]: p["reason"] for p in prev_redrafted["dirty_parts"]}
            self.assertEqual(reasons_by_id[pt1], "never_graded")
            self.assertEqual(reasons_by_id[pt2], "modified_since_last_grade")

            # 7. HTTP 404 and 405 contracts
            st_404, _ = srv.request_json("GET", "/api/papers/999999/accuracy-preview")
            self.assertEqual(st_404, 404)
            st_405, _ = srv.request_json("POST", f"/api/papers/{pid}/accuracy-preview", {})
            self.assertEqual(st_405, 405)

    def test_accuracy_preview_head_method_and_empty_paper_contracts(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            # 1. Completely empty paper (0 sections, 0 paragraphs, 0 parts)
            st, empty_paper = srv.request_json(
                "POST",
                "/api/papers",
                {
                    "title": "Zero-Part Paper",
                    "thesis": "",
                    "author": "",
                    "init_structure": False,
                },
            )
            self.assertEqual(st, 201)
            empty_pid = int(empty_paper["id"])

            st_prev, empty_prev = srv.request_json(
                "GET", f"/api/papers/{empty_pid}/accuracy-preview"
            )
            self.assertEqual(st_prev, 200)
            self.assertEqual(empty_prev["paper_id"], empty_pid)
            self.assertEqual(empty_prev["total_parts"], 0)
            self.assertEqual(empty_prev["drafted_parts"], 0)
            self.assertEqual(empty_prev["dirty_count"], 0)
            self.assertEqual(empty_prev["cached_count"], 0)
            self.assertEqual(empty_prev["empty_count"], 0)
            self.assertEqual(empty_prev["modified_since_grade_count"], 0)
            self.assertEqual(empty_prev["modified_since_last_grade_count"], 0)
            self.assertEqual(empty_prev["never_graded_count"], 0)
            self.assertEqual(empty_prev["will_grade_incremental"], 0)
            self.assertEqual(empty_prev["will_grade_force"], 0)
            self.assertEqual(empty_prev["dirty_parts"], [])
            self.assertEqual(empty_prev["cached_parts"], [])
            self.assertEqual(empty_prev["empty_parts"], [])
            self.assertEqual(
                empty_prev["status_counts"],
                {"green": 0, "yellow": 0, "red": 0, "ungraded": 0},
            )

            # Empty section + empty paragraph shell paper also previews with 0 parts cleanly
            st, sec = srv.request_json(
                "POST",
                f"/api/papers/{empty_pid}/sections",
                {"title": "1. Shell", "job": "", "init_children": False},
            )
            self.assertEqual(st, 201)
            st, _ = srv.request_json(
                "POST",
                f"/api/sections/{sec['id']}/paragraphs",
                {"job": "", "init_children": False},
            )
            self.assertEqual(st, 201)
            st_shell, shell_prev = srv.request_json(
                "GET", f"/api/papers/{empty_pid}/accuracy-preview"
            )
            self.assertEqual(st_shell, 200)
            self.assertEqual(shell_prev["total_parts"], 0)

            # 2. HEAD /api/papers/{id}/accuracy-preview succeeds with 200, JSON headers, Content-Length > 0, and empty body
            ids = _seed_two_section_paper(srv)
            pop_pid = ids["paper_id"]
            st_p, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{ids['pt1']}",
                {"draft_text": "One drafted sentence for HEAD preview check."},
            )
            self.assertEqual(st_p, 200)

            st_get, hdrs_get, body_get = srv.request(
                "GET", f"/api/papers/{pop_pid}/accuracy-preview"
            )
            self.assertEqual(st_get, 200)
            self.assertGreater(len(body_get), 100)

            for target_pid in (empty_pid, pop_pid):
                st_head, hdrs_head, body_head = srv.request(
                    "HEAD", f"/api/papers/{target_pid}/accuracy-preview"
                )
                self.assertEqual(st_head, 200)
                self.assertEqual(body_head, b"")
                self.assertIn("application/json", hdrs_head.get("content-type", "").lower())
                self.assertEqual(hdrs_head.get("cache-control"), "no-store")
                self.assertGreater(int(hdrs_head.get("content-length", "0")), 100)

            st_head_404, _, body_head_404 = srv.request(
                "HEAD", "/api/papers/999999/accuracy-preview"
            )
            self.assertEqual(st_head_404, 404)
            self.assertEqual(body_head_404, b"")


def _lex_and_check_es2022_module(path: Path) -> str:
    """Lex an ES2022 source file, asserting balanced delimiters/strings/templates/regexes/comments.

    Returns a stripped source representation (comments and string/regex contents blanked)
    suitable for reliable top-level `import` / `export` inspection without false matches.
    """
    src = path.read_text(encoding="utf-8")
    n = len(src)
    i = 0

    # Stack entries: ("(", idx) | ("[", idx) | ("{", idx) | ("${", idx)
    stack: list[tuple[str, int]] = []
    out_chars: list[str] = []

    regex_capable = True
    prev_word = ""
    regex_After_Keywords = {
        "return",
        "throw",
        "case",
        "delete",
        "void",
        "typeof",
        "instanceof",
        "in",
        "of",
        "new",
        "yield",
        "await",
        "else",
        "do",
    }

    def scan_template(start_idx: int) -> int:
        idx = start_idx + 1  # skip opening `
        out_chars.append("``")
        while idx < n:
            ch_t = src[idx]
            if ch_t == "\\":
                idx += 2
                continue
            if ch_t == "`":
                return idx + 1
            if ch_t == "$" and idx + 1 < n and src[idx + 1] == "{":
                stack.append(("${", idx))
                return idx + 2
            idx += 1
        raise AssertionError(f"Unterminated template literal in {path} starting at offset {start_idx}")

    while i < n:
        ch = src[i]

        if ch in (" ", "\t", "\r", "\n"):
            out_chars.append(ch)
            i += 1
            continue

        # Single-line comment
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] != "\n":
                i += 1
            continue

        # Multi-line comment
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            start_c = i
            i += 2
            closed = False
            while i + 1 < n:
                if src[i] == "*" and src[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if src[i] == "\n":
                    out_chars.append("\n")
                i += 1
            if not closed:
                raise AssertionError(f"Unterminated block comment in {path} at offset {start_c}")
            continue

        # Quoted strings
        if ch in ("'", '"'):
            quote = ch
            start_s = i
            out_chars.append(quote)
            i += 1
            closed = False
            while i < n:
                c = src[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "\n":
                    raise AssertionError(f"Unescaped newline in string literal in {path} at {start_s}")
                if c == quote:
                    out_chars.append(quote)
                    i += 1
                    closed = True
                    break
                out_chars.append(c)
                i += 1
            if not closed:
                raise AssertionError(f"Unterminated string literal in {path} at {start_s}")
            regex_capable = False
            prev_word = ""
            continue

        # Template literal start
        if ch == "`":
            next_i = scan_template(i)
            if stack and stack[-1][0] == "${" and stack[-1][1] == next_i - 2:
                regex_capable = True
                prev_word = ""
            else:
                regex_capable = False
                prev_word = ""
            i = next_i
            continue

        # Regex literal vs division operator
        if ch == "/":
            if regex_capable:
                start_r = i
                i += 1
                in_char_class = False
                closed = False
                while i < n:
                    rc = src[i]
                    if rc == "\\":
                        i += 2
                        continue
                    if rc == "\n":
                        raise AssertionError(f"Unterminated regex literal in {path} at {start_r}")
                    if rc == "[":
                        in_char_class = True
                    elif rc == "]" and in_char_class:
                        in_char_class = False
                    elif rc == "/" and not in_char_class:
                        i += 1
                        while i < n and src[i].isalpha():
                            i += 1
                        closed = True
                        break
                    i += 1
                if not closed:
                    raise AssertionError(f"Unterminated regex literal in {path} at {start_r}")
                out_chars.append("/re/")
                regex_capable = False
                prev_word = ""
                continue
            else:
                out_chars.append("/")
                i += 1
                regex_capable = True
                prev_word = ""
                continue

        # Opening delimiters
        if ch in ("(", "[", "{"):
            stack.append((ch, i))
            out_chars.append(ch)
            i += 1
            regex_capable = True
            prev_word = ""
            continue

        # Closing delimiters (including resuming a template literal on `}` matching `${`)
        if ch in (")", "]", "}"):
            if not stack:
                raise AssertionError(f"Unmatched closing '{ch}' in {path} at offset {i}")
            top, open_idx = stack.pop()
            if ch == ")" and top != "(":
                raise AssertionError(f"Mismatched ')' for '{top}'@{open_idx} in {path}@{i}")
            if ch == "]" and top != "[":
                raise AssertionError(f"Mismatched ']' for '{top}'@{open_idx} in {path}@{i}")
            if ch == "}":
                if top == "${":
                    next_i = scan_template(i)
                    if stack and stack[-1][0] == "${" and stack[-1][1] == next_i - 2:
                        regex_capable = True
                    else:
                        regex_capable = False
                    prev_word = ""
                    i = next_i
                    continue
                if top != "{":
                    raise AssertionError(f"Mismatched '}}' for '{top}'@{open_idx} in {path}@{i}")
            out_chars.append(ch)
            i += 1
            regex_capable = False
            prev_word = ""
            continue

        # Identifiers / keywords
        if ch.isalpha() or ch in ("_", "$"):
            start_w = i
            i += 1
            while i < n and (src[i].isalnum() or src[i] in ("_", "$")):
                i += 1
            word = src[start_w:i]
            out_chars.append(word)
            prev_word = word
            regex_capable = word in regex_After_Keywords
            continue

        # Numeric literals
        if ch.isdigit():
            start_n = i
            i += 1
            while i < n and (src[i].isalnum() or src[i] in (".", "_")):
                i += 1
            out_chars.append(src[start_n:i])
            regex_capable = False
            prev_word = ""
            continue

        # ++ / -- postfix/prefix
        if ch in ("+", "-") and i + 1 < n and src[i + 1] == ch:
            out_chars.append(ch * 2)
            i += 2
            # Leave regex_capable False after postfix ++/--
            prev_word = ""
            continue

        # Other punctuation/operators
        out_chars.append(ch)
        i += 1
        regex_capable = True
        prev_word = ""

    if stack:
        raise AssertionError(f"Unclosed delimiters in {path}: {stack}")

    return "".join(out_chars)


def _extract_esm_exports(cleaned_src: str) -> set[str]:
    exports: set[str] = set()
    for m in re.finditer(
        r"\bexport\s+(?:async\s+)?(?:function|const|let|var|class)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
        cleaned_src,
    ):
        exports.add(m.group(1))
    for m in re.finditer(r"\bexport\s*\{([^}]+)\}", cleaned_src):
        for item in m.group(1).split(","):
            tok = item.strip()
            if not tok:
                continue
            parts = re.split(r"\s+as\s+", tok)
            exports.add(parts[-1].strip())
    if re.search(r"\bexport\s+default\b", cleaned_src):
        exports.add("default")
    return exports


def _extract_esm_imports(cleaned_src: str) -> list[tuple[str, list[str]]]:
    imports: list[tuple[str, list[str]]] = []
    pattern = re.compile(
        r"\bimport\s+([\s\S]*?)\s+from\s+['\"]([^'\"]+)['\"]",
    )
    for m in pattern.finditer(cleaned_src):
        clause = m.group(1).strip()
        specifier = m.group(2).strip()
        symbols: list[str] = []
        brace_m = re.search(r"\{([\s\S]*?)\}", clause)
        if brace_m:
            for item in brace_m.group(1).split(","):
                tok = item.strip()
                if not tok:
                    continue
                orig = re.split(r"\s+as\s+", tok)[0].strip()
                if orig:
                    symbols.append(orig)
            prefix = clause[: brace_m.start()].strip().rstrip(",").strip()
            if prefix and not prefix.startswith("*"):
                symbols.append("default")
        elif clause.startswith("*"):
            pass
        elif clause:
            symbols.append("default")
        imports.append((specifier, symbols))
    for side_m in re.finditer(r"\bimport\s+['\"]([^'\"]+)['\"]", cleaned_src):
        imports.append((side_m.group(1).strip(), []))
    for reexp_m in re.finditer(
        r"\bexport\s+\{([^}]*)\}\s+from\s+['\"]([^'\"]+)['\"]", cleaned_src
    ):
        re_syms: list[str] = []
        for item in reexp_m.group(1).split(","):
            tok = item.strip()
            if not tok:
                continue
            orig = re.split(r"\s+as\s+", tok)[0].strip()
            if orig:
                re_syms.append(orig)
        imports.append((reexp_m.group(2).strip(), re_syms))
    for star_m in re.finditer(r"\bexport\s+\*\s+from\s+['\"]([^'\"]+)['\"]", cleaned_src):
        imports.append((star_m.group(1).strip(), []))
    return imports


class Wave4PolishAndFrontendContractTests(unittest.TestCase):
    def test_resolve_data_paths_db_without_data_dir_modes_and_readme_documentation(self) -> None:
        saved_env = {
            k: os.environ.get(k)
            for k in ("GLOSS_DATA_DIR", "GLOSS_DB_PATH", "XDG_DATA_HOME")
        }
        try:
            for k in saved_env:
                os.environ.pop(k, None)

            with tempfile.TemporaryDirectory(prefix="gloss-w4-paths-") as td:
                root = Path(td)

                # 1. File-backed --db inside a pre-existing 0755 parent without --data-dir:
                # derives data_dir & secrets.json from --db parent and preserves 0755 permissions!
                existing_parent = root / "pre_existing_dir"
                existing_parent.mkdir(mode=0o755)
                os.chmod(existing_parent, 0o755)
                d_dir1, db_p1, sec_p1 = resolve_data_paths(
                    data_dir=None, db_path=existing_parent / "paper.db"
                )
                self.assertEqual(d_dir1, existing_parent.resolve())
                self.assertEqual(db_p1, (existing_parent / "paper.db").resolve())
                self.assertEqual(sec_p1, (existing_parent / "secrets.json").resolve())
                self.assertEqual(stat.S_IMODE(os.stat(existing_parent).st_mode), 0o755)

                # 2. File-backed --db (via GLOSS_DB_PATH env) inside a newly created parent without --data-dir:
                # creates parent directory with 0700 permissions
                new_parent = root / "created_by_gloss"
                os.environ["GLOSS_DB_PATH"] = str(new_parent / "env.db")
                d_dir2, db_p2, sec_p2 = resolve_data_paths()
                os.environ.pop("GLOSS_DB_PATH", None)
                self.assertEqual(d_dir2, new_parent.resolve())
                self.assertEqual(db_p2, (new_parent / "env.db").resolve())
                self.assertEqual(sec_p2, (new_parent / "secrets.json").resolve())
                self.assertEqual(stat.S_IMODE(os.stat(new_parent).st_mode), 0o700)

                # 3. --db :memory: without --data-dir: falls back to $XDG_DATA_HOME/gloss (0700) for secrets.json
                xdg_home = root / "xdg_data"
                os.environ["XDG_DATA_HOME"] = str(xdg_home)
                d_dir3, db_p3, sec_p3 = resolve_data_paths(data_dir=None, db_path=":memory:")
                self.assertEqual(db_p3, Path(":memory:"))
                self.assertEqual(d_dir3, (xdg_home / "gloss").resolve())
                self.assertEqual(sec_p3, (xdg_home / "gloss" / "secrets.json").resolve())
                self.assertEqual(stat.S_IMODE(os.stat(d_dir3).st_mode), 0o700)

                # 4. Both --data-dir and --db provided: secrets.json in --data-dir (0700), SQLite at --db
                explicit_data = root / "explicit_data"
                separate_db_dir = root / "separate_db_dir"
                separate_db_dir.mkdir(mode=0o755)
                os.chmod(separate_db_dir, 0o755)
                d_dir4, db_p4, sec_p4 = resolve_data_paths(
                    data_dir=explicit_data,
                    db_path=separate_db_dir / "custom.sqlite",
                )
                self.assertEqual(d_dir4, explicit_data.resolve())
                self.assertEqual(sec_p4, (explicit_data / "secrets.json").resolve())
                self.assertEqual(db_p4, (separate_db_dir / "custom.sqlite").resolve())
                self.assertEqual(stat.S_IMODE(os.stat(explicit_data).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(separate_db_dir).st_mode), 0o755)
        finally:
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # Verify README.md accurately documents resolve_data_paths() --db without --data-dir & Wave-4 endpoints
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for needle in (
            "resolve_data_paths()",
            "GLOSS_DB_PATH",
            "GLOSS_DATA_DIR",
            ":memory:",
            "XDG_DATA_HOME",
            "preserves its existing directory permissions",
            "/api/papers/{id}/accuracy-preview",
            "/api/parts/{id}/move",
            "/api/papers/{id}/duplicate",
            "node --test tests/js/*.test.mjs",
        ):
            self.assertIn(needle, readme, f"README.md missing expected Wave-4 documentation: {needle}")

    def test_db_wave3_polish_invariants_and_modified_since_last_grade_hydration(self) -> None:
        # Source-level check confirming Wave-3 redundant expressions remain simplified in gloss/db.py
        db_src = (REPO_ROOT / "gloss" / "db.py").read_text(encoding="utf-8")
        self.assertIn("elif drafted_parts == 0:", db_src)
        self.assertNotIn("elif drafted_parts == 0 and satisfied_parts == 0", db_src)
        self.assertIn(
            "rollup_stale = (has_drafts or rollup_feedback is not None) and (current_hash != stored_hash)",
            db_src,
        )
        init_match = re.search(
            r"def _initialize\(self\) -> None:[\s\S]*?(?=\n    @staticmethod|\n    def )",
            db_src,
        )
        self.assertIsNotNone(init_match)
        self.assertEqual(init_match.group(0).count("_chmod_db_files("), 2)

        # Runtime invariants on temporary Database
        with tempfile.TemporaryDirectory(prefix="gloss-w4-dbpolish-") as td:
            db = Database(Path(td) / "gloss.db")
            try:
                paper = db.create_paper(title="Polish Invariants", init_structure=False)
                sec = db.create_section(paper["id"], "Section 1", init_children=False)
                para = db.create_paragraph(sec["id"], "Paragraph job", init_children=False)

                # Whitespace-only draft_text in create_part normalizes to "" and 0 sentences
                pt = db.create_part(para["id"], job="Part job", draft_text="  \n\t  ")
                self.assertEqual(pt["draft_text"], "")
                self.assertEqual(pt["sentence_count"], 0)
                self.assertFalse(pt["accuracy_stale"])
                self.assertFalse(pt["modified_since_last_grade"])
                self.assertEqual(
                    compute_paragraph_job_rollup([pt])["status"], "not_started"
                )

                # Coalescing quote_verified_at / quote_checked_at when only one column is populated
                with db.write_tx() as conn:
                    conn.execute(
                        "UPDATE parts SET quote_verified_at = NULL, quote_checked_at = ? WHERE id = ?",
                        ("2026-06-01T12:00:00Z", pt["id"]),
                    )
                hydrated_from_checked = db.get_part(pt["id"])
                self.assertEqual(hydrated_from_checked["quote_verified_at"], "2026-06-01T12:00:00Z")
                self.assertEqual(hydrated_from_checked["quote_checked_at"], "2026-06-01T12:00:00Z")

                with db.write_tx() as conn:
                    conn.execute(
                        "UPDATE parts SET quote_verified_at = ?, quote_checked_at = NULL WHERE id = ?",
                        ("2026-06-02T12:00:00Z", pt["id"]),
                    )
                hydrated_from_verified = db.get_part(pt["id"])
                self.assertEqual(hydrated_from_verified["quote_verified_at"], "2026-06-02T12:00:00Z")
                self.assertEqual(hydrated_from_verified["quote_checked_at"], "2026-06-02T12:00:00Z")

                # Drafted never-graded part: accuracy_stale=True, modified_since_last_grade=False
                pt_drafted = db.update_part(pt["id"], draft_text="First sentence. Second sentence.")
                self.assertTrue(pt_drafted["accuracy_stale"])
                self.assertFalse(pt_drafted["modified_since_last_grade"])

                # Record evaluation matching hash -> both accuracy_stale and modified_since_last_grade False
                h = compute_part_grade_hash(pt_drafted["draft_text"], pt_drafted["job"], [])
                db.record_accuracy_evaluation(
                    paper_id=paper["id"],
                    part_id=pt["id"],
                    graded_hash=h,
                    draft_snapshot=pt_drafted["draft_text"],
                    job_snapshot=pt_drafted["job"],
                    provider="openai",
                    model="gpt-4.1",
                    status="yellow",
                    summary="Needs citation.",
                    rationale="Add page number.",
                    citations=[],
                    quote_verifications=[],
                    trigger_source="test",
                )
                graded_pt = db.get_part(pt["id"])
                self.assertFalse(graded_pt["accuracy_stale"])
                self.assertFalse(graded_pt["modified_since_last_grade"])

                # Edit draft after grading -> both accuracy_stale and modified_since_last_grade True
                edited_pt = db.update_part(
                    pt["id"], draft_text="First sentence revised. Second sentence."
                )
                self.assertTrue(edited_pt["accuracy_stale"])
                self.assertTrue(edited_pt["modified_since_last_grade"])

                # split_part creates a clean non-destructive "split" revision snapshot
                split_res = db.split_part(pt["id"], sentence_index=1)
                self.assertIsNotNone(split_res["snapshot_revision"])
                self.assertEqual(split_res["snapshot_revision"]["reason"], "split")
                self.assertEqual(
                    split_res["snapshot_revision"]["draft_text"],
                    "First sentence revised. Second sentence.",
                )
            finally:
                db.close()

    def test_wave4_ui_hooks_package_json_and_static_serving_traversal_guard(self) -> None:
        # 1. Root package.json manifest outside gloss/static/ with zero dependencies
        pkg_path = REPO_ROOT / "package.json"
        self.assertTrue(pkg_path.is_file())
        self.assertFalse(pkg_path.resolve().is_relative_to(STATIC_DIR.resolve()))
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
        self.assertIs(pkg.get("private"), True)
        self.assertEqual(pkg.get("type"), "module")
        self.assertFalse(pkg.get("dependencies"))
        self.assertFalse(pkg.get("devDependencies"))

        # 2. HTTP static serving of workbench_helpers.js and traversal block against package.json
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            st_js, hdrs_js, body_js = srv.request("GET", "/static/js/workbench_helpers.js")
            self.assertEqual(st_js, 200)
            self.assertIn("javascript", hdrs_js.get("content-type", "").lower())
            self.assertIn(b"export function extractPrintedPageLocator", body_js)
            self.assertIn(b"export function mergePageLocators", body_js)

            for traversal_path in (
                "/static/../../package.json",
                "/static/%2e%2e/%2e%2e/package.json",
            ):
                st_trav, _, _ = srv.request("GET", traversal_path)
                self.assertEqual(st_trav, 403)

        # 3. Wave-4 DOM, API, and stylesheet contracts
        js_dir = STATIC_DIR / "js"
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
        api_js = (js_dir / "api.js").read_text(encoding="utf-8")
        app_js = (js_dir / "app.js").read_text(encoding="utf-8")
        editor_js = (js_dir / "editor.js").read_text(encoding="utf-8")
        manuscript_js = (js_dir / "manuscript.js").read_text(encoding="utf-8")
        library_js = (js_dir / "library.js").read_text(encoding="utf-8")
        state_js = (js_dir / "state.js").read_text(encoding="utf-8")
        wb_js = (js_dir / "workbench_helpers.js").read_text(encoding="utf-8")

        # index.html hooks for Split Companion Pane, Sweep Preview Popover, and Duplicate Paper
        for html_token in (
            'id="duplicate-paper-btn"',
            'id="sweep-preview-btn"',
            'id="sweep-dirty-badge"',
            'id="sweep-preview-popover"',
            'data-companion-mode="manuscript"',
            'data-companion-mode="reading"',
            'id="companion-manuscript-view"',
            'id="companion-reading-view"',
            'id="pinned-reading-root"',
            'id="companion-active-part-badge"',
        ):
            self.assertIn(html_token, index_html)

        # api.js Wave-4 endpoints
        for api_token in (
            "getPaperAccuracyPreview:",
            "/accuracy-preview",
            "duplicatePaper:",
            "/duplicate",
            "movePart:",
        ):
            self.assertIn(api_token, api_js)

        # Split-Screen Writing Workbench & Pinned Reading quote+locator insertion hooks
        for ms_token in (
            "is-active-part",
            "is-active-empty-anchor",
            "sel.isCollapsed",
            "syncManuscriptActivePart",
            "renderPinnedReadingPane",
            'data-workbench-action="insert-selected-quote"',
            "pinned-reading-select",
        ):
            self.assertIn(ms_token, manuscript_js)
        self.assertIn('data-workbench-action="insert-passage-quote"', wb_js)
        self.assertIn('data-lib-action="pin-reading"', library_js)
        self.assertIn("Pin to Split", library_js)
        self.assertIn("insertQuoteIntoActivePart", editor_js)
        self.assertIn("setCompanionMode", state_js)
        self.assertIn("pinReadingInState", state_js)

        # Sweep Preview popover & per-Part stale grade indicator
        for app_token in (
            "Grade Changed Parts Now",
            "Force Full Re-grade",
            'data-sweep-action="run-dirty"',
            'data-sweep-action="run-force"',
            "data-sweep-jump-part",
            "duplicateCurrentPaper",
        ):
            self.assertIn(app_token, app_js)
        self.assertIn("data-part-modified-badge", editor_js)
        self.assertIn("Modified since last grade", editor_js)

        # Cross-paragraph Move to Paragraph & Paper card Duplicate hooks
        for ed_token in (
            'data-action="duplicate-paper"',
            'data-action="toggle-move-part-panel"',
            "data-move-part-panel",
            "data-move-target-paragraph",
            "data-move-target-position",
            'data-action="confirm-move-part-paragraph"',
        ):
            self.assertIn(ed_token, editor_js)

        # Stylesheet rules for Split Workbench, Pinned Reading, Sweep Preview, and Move panel
        for css_token in (
            ".companion-mode-bar",
            ".is-active-part",
            ".pinned-passage-card",
            ".sweep-preview-popover",
            ".modified-grade-badge",
            ".part-move-panel",
        ):
            self.assertIn(css_token, app_css)

    def test_split_workbench_selection_isolation_active_part_sync_and_keyboard_contracts(
        self,
    ) -> None:
        js_dir = STATIC_DIR / "js"
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
        app_js = (js_dir / "app.js").read_text(encoding="utf-8")
        editor_js = (js_dir / "editor.js").read_text(encoding="utf-8")
        manuscript_js = (js_dir / "manuscript.js").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

        def _extract_js_brace_block(src: str, header_regex: str) -> str:
            m = re.search(header_regex, src)
            self.assertIsNotNone(m, f"Missing JS block matching {header_regex}")
            assert m is not None
            open_brace = src.find("{", m.end() - 1)
            self.assertGreaterEqual(open_brace, 0)
            depth = 0
            for idx_b in range(open_brace, len(src)):
                if src[idx_b] == "{":
                    depth += 1
                elif src[idx_b] == "}":
                    depth -= 1
                    if depth == 0:
                        return src[open_brace + 1 : idx_b]
            self.fail(f"Unclosed brace block for {header_regex}")

        # 1. manuscript.js: #pinned-passages-list selection scoping, .pinned-passage-head removal,
        #    cross-card mergePageLocators, and initial active-Part highlight / button title sync
        capture_body = _extract_js_brace_block(
            manuscript_js,
            r"function\s+captureCurrentReadingSelection\s*\([^)]*\)\s*\{",
        )
        for sel_token in (
            "#pinned-passages-list",
            "passagesList.contains(anchorNode)",
            "passagesList.contains(focusNode)",
            "[data-passage-text]",
            "cloneContents",
            ".pinned-passage-head",
            ".pinned-reading-toolbar",
            ".remove()",
            "mergePageLocators(anchorLoc, focusLoc)",
        ):
            self.assertIn(
                sel_token,
                capture_body,
                f"captureCurrentReadingSelection() missing expected guard: {sel_token}",
            )

        for sync_token in (
            "function resolveManuscriptActivePartId(",
            "resolveDisplayActivePart(paper)?.part?.id",
            ".pinned-insert-block-btn",
        ):
            self.assertIn(sync_token, manuscript_js)

        # 2. app.css: user-select: none on toolbar & passage headers, user-select: text on body,
        #    and sticky top: 0 (not negative -20px) on .pinned-reading-toolbar
        def _extract_css_rule(selector: str) -> str:
            m = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", app_css)
            self.assertIsNotNone(m, f"Missing CSS rule for {selector} in app.css")
            assert m is not None
            return m.group(1)

        toolbar_css = _extract_css_rule(".pinned-reading-toolbar")
        self.assertRegex(toolbar_css, r"\bposition\s*:\s*sticky\s*;")
        self.assertRegex(toolbar_css, r"\btop\s*:\s*0(?:px)?\s*;")
        self.assertNotIn("-20px", toolbar_css)
        self.assertRegex(toolbar_css, r"\buser-select\s*:\s*none\s*;")

        head_css = _extract_css_rule(".pinned-passage-head")
        self.assertRegex(head_css, r"\buser-select\s*:\s*none\s*;")

        passage_text_css = _extract_css_rule(".pinned-passage-text")
        self.assertRegex(passage_text_css, r"\buser-select\s*:\s*text\s*;")

        # 3. editor.js & app.js: closeMovePartPanel export, Escape priority & focus restoration,
        #    KeyS / KeyR Split Workbench shortcuts, and Left/Right tablist arrow navigation
        self.assertIn("export function closeMovePartPanel(", editor_js)
        self.assertIn('[data-action="toggle-move-part-panel"]', editor_js)

        esc_body = _extract_js_brace_block(
            app_js,
            r'if\s*\(\s*ev\.key\s*===\s*"Escape"\s*\)\s*\{',
        )
        idx_sweep = esc_body.find("closeSweepPreviewPopover({ restoreFocus: true })")
        idx_lib = esc_body.find("closeLibraryDrawer()")
        idx_move = esc_body.find("closeMovePartPanel({ restoreFocus: true })")
        idx_focus = esc_body.find("setFocusMode(false)")
        self.assertGreaterEqual(idx_sweep, 0)
        self.assertGreater(idx_lib, idx_sweep)
        self.assertGreater(idx_move, idx_lib)
        self.assertGreater(idx_focus, idx_move)
        self.assertIn("state.openMovePartId !== null", esc_body)

        for app_shortcut_token in (
            'ev.code === "KeyS"',
            'ev.code === "KeyR"',
            'attachTablistArrowNav(".view-mode-group", "[data-view-mode]")',
            'attachTablistArrowNav(".companion-tabs", "[data-companion-mode]")',
            'ev.key !== "ArrowLeft"',
            'ev.key !== "ArrowRight"',
        ):
            self.assertIn(app_shortcut_token, app_js)

        self.assertRegex(
            index_html,
            r'class="companion-tabs"[^>]*\brole="tablist"',
        )
        self.assertIn("Alt+S", index_html)
        self.assertIn("Alt+R", index_html)
        self.assertIn("Alt+S", readme)
        self.assertIn("Alt+R", readme)

    def test_es2022_modules_and_js_unit_suites_static_graph_and_optional_node_runner(self) -> None:
        js_dir = STATIC_DIR / "js"
        js_Tests_dir = REPO_ROOT / "tests" / "js"

        app_modules = sorted(js_dir.glob("*.js"))
        test_modules = sorted(js_Tests_dir.glob("*.test.mjs"))
        for required_app_mod in (
            "api.js",
            "app.js",
            "editor.js",
            "library.js",
            "manuscript.js",
            "modals.js",
            "sentences.js",
            "state.js",
            "workbench_helpers.js",
        ):
            self.assertTrue(
                (js_dir / required_app_mod).is_file(),
                f"Missing required frontend ES2022 module: gloss/static/js/{required_app_mod}",
            )
        for required_test in (
            "sentences.test.mjs",
            "state.test.mjs",
            "dom_helpers.test.mjs",
            "helpers.test.mjs",
        ):
            self.assertTrue(
                (js_Tests_dir / required_test).is_file(),
                f"Missing required Node unit test suite: tests/js/{required_test}",
            )

        # 1. Lex every JS and MJS file (balanced delimiters, strings, template literals, regexes, comments)
        cleaned_by_path: dict[Path, str] = {}
        exports_by_path: dict[Path, set[str]] = {}
        imports_by_path: dict[Path, list[tuple[str, list[str]]]] = {}
        for mod_path in [*app_modules, *test_modules]:
            resolved_mod = mod_path.resolve()
            cleaned = _lex_and_check_es2022_module(resolved_mod)
            self.assertNotRegex(
                cleaned,
                r"\bmodule\.exports\b|\brequire\s*\(",
                f"CommonJS construct found in ES2022 module {mod_path.name}",
            )
            cleaned_by_path[resolved_mod] = cleaned
            exports_by_path[resolved_mod] = _extract_esm_exports(cleaned)
            imports_by_path[resolved_mod] = _extract_esm_imports(cleaned)

        # 2. Verify every relative import resolves to an existing module and valid exported symbols
        resolved_test_set = {p.resolve() for p in test_modules}
        for mod_path, imports in imports_by_path.items():
            if mod_path in resolved_test_set:
                specifiers = {sp for sp, _ in imports}
                self.assertIn("node:test", specifiers, f"{mod_path.name} must import node:test")
                self.assertIn(
                    "node:assert/strict",
                    specifiers,
                    f"{mod_path.name} must import node:assert/strict",
                )
            for specifier, symbols in imports:
                if specifier.startswith("node:"):
                    continue
                self.assertTrue(
                    specifier.startswith("./") or specifier.startswith("../"),
                    f"Unexpected bare import '{specifier}' in {mod_path.name}",
                )
                target = (mod_path.parent / specifier).resolve()
                self.assertIn(
                    target,
                    exports_by_path,
                    f"Unresolved import '{specifier}' from {mod_path.name}",
                )
                available = exports_by_path[target]
                for sym in symbols:
                    self.assertIn(
                        sym,
                        available,
                        f"Symbol '{sym}' imported by {mod_path.name} is not exported by {target.name}",
                    )

        # Explicit Round-2 symbol export/import resolution checks
        wb_resolved = (js_dir / "workbench_helpers.js").resolve()
        ms_resolved = (js_dir / "manuscript.js").resolve()
        ed_resolved = (js_dir / "editor.js").resolve()
        app_resolved = (js_dir / "app.js").resolve()
        helpers_test_resolved = (js_Tests_dir / "helpers.test.mjs").resolve()

        self.assertIn("mergePageLocators", exports_by_path[wb_resolved])
        self.assertTrue(
            any(
                (ms_resolved.parent / sp).resolve() == wb_resolved and "mergePageLocators" in syms
                for sp, syms in imports_by_path[ms_resolved]
                if not sp.startswith("node:")
            ),
            "manuscript.js must import mergePageLocators from workbench_helpers.js",
        )
        self.assertTrue(
            any(
                (helpers_test_resolved.parent / sp).resolve() == wb_resolved
                and "mergePageLocators" in syms
                for sp, syms in imports_by_path[helpers_test_resolved]
                if not sp.startswith("node:")
            ),
            "tests/js/helpers.test.mjs must import mergePageLocators from workbench_helpers.js",
        )
        self.assertIn("closeMovePartPanel", exports_by_path[ed_resolved])
        self.assertTrue(
            any(
                (app_resolved.parent / sp).resolve() == ed_resolved
                and "closeMovePartPanel" in syms
                for sp, syms in imports_by_path[app_resolved]
                if not sp.startswith("node:")
            ),
            "app.js must import closeMovePartPanel from editor.js",
        )

        # 3. Verify pure headless modules avoid unguarded browser globals
        for pure_name in ("sentences.js", "workbench_helpers.js"):
            pure_clean = cleaned_by_path[(js_dir / pure_name).resolve()]
            self.assertNotRegex(pure_clean, r"\b(?:window|document)\b")
        self.assertNotRegex(
            wb_resolved.read_text(encoding="utf-8"),
            r"\b(?:window|document)\b",
        )
        state_raw = (js_dir / "state.js").read_text(encoding="utf-8")
        self.assertIn('typeof document === "undefined"', state_raw)
        self.assertNotRegex(cleaned_by_path[(js_dir / "state.js").resolve()], r"\bwindow\b")

        # 4. Verify test vectors in sentences.test.mjs match gloss.text_metrics.split_academic_sentences
        sentences_test_src = (js_Tests_dir / "sentences.test.mjs").read_text(encoding="utf-8")
        literal_pairs = re.findall(
            r'assertSentenceParity\(\s*("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')\s*,\s*\[([\s\S]*?)\]\s*\)',
            sentences_test_src,
        )
        self.assertGreaterEqual(len(literal_pairs), 35)
        for raw_input_lit, raw_expected_list in literal_pairs:
            norm_in = (
                "'" + raw_input_lit[1:-1].replace('"', '\\"') + "'"
                if raw_input_lit.startswith("'")
                else raw_input_lit
            )
            if norm_in.startswith("'"):
                text_val = json.loads('"' + raw_input_lit[1:-1].replace('"', '\\"').replace("\\'", "'") + '"')
            else:
                text_val = json.loads(raw_input_lit)
            arr_json = "[" + re.sub(r",\s*$", "", raw_expected_list.strip()) + "]"
            # Only parse literal string arrays (skip variable references like [quine])
            if re.fullmatch(r'\[\s*(?:(?:"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\')\s*,?\s*)*\]', arr_json):
                item_lits = re.findall(r'"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'', arr_json)
                expected_list = [
                    json.loads('"' + lit[1:-1].replace('"', '\\"').replace("\\'", "'") + '"')
                    if lit.startswith("'")
                    else json.loads(lit)
                    for lit in item_lits
                ]
                self.assertEqual(
                    split_academic_sentences(text_val),
                    expected_list,
                    f"JS/Python parity vector mismatch for {text_val!r}",
                )

        # 5. Directly extract and exercise workbench_helpers.js regexes in Python so ordering
        #    and boundary regressions (e.g. "printed pages" vs "pp.", roman ranges vs "[pi]")
        #    are caught deterministically even on hosts without Node installed.
        wb_src = (js_dir / "workbench_helpers.js").read_text(encoding="utf-8")

        def _compile_js_regex_literal(pattern_str: str, flags_str: str) -> re.Pattern[str]:
            py_flags = 0
            if "i" in flags_str:
                py_flags |= re.IGNORECASE
            if "m" in flags_str:
                py_flags |= re.MULTILINE
            if "s" in flags_str:
                py_flags |= re.DOTALL
            return re.compile(pattern_str, py_flags)

        def _extract_wb_const_regex(const_name: str) -> re.Pattern[str]:
            m = re.search(
                rf"\bconst\s+{re.escape(const_name)}\s*=\s*/((?:\\.|\[(?:\\.|[^\]])*\]|[^/\n])+)/([a-z]*)\s*;",
                wb_src,
            )
            self.assertIsNotNone(
                m, f"Missing regex constant {const_name} in workbench_helpers.js"
            )
            assert m is not None
            return _compile_js_regex_literal(m.group(1), m.group(2))

        page_banner_re = _extract_wb_const_regex("PAGE_BANNER_RE")
        page_banner_inline_re = _extract_wb_const_regex("PAGE_BANNER_INLINE_RE")
        bracket_prefix_re = _extract_wb_const_regex("BRACKET_PAGE_PREFIX_RE")
        bracket_inline_re = _extract_wb_const_regex("BRACKET_PAGE_INLINE_RE")
        printed_inline_re = _extract_wb_const_regex("PRINTED_INLINE_RE")
        numbered_hit_re = _extract_wb_const_regex("NUMBERED_SEARCH_HIT_RE")
        strict_roman_re = _extract_wb_const_regex("STRICT_ROMAN_RE")

        # Extract ordered .replace(/.../flags, "...") pipeline directly from normalizePageNum()
        norm_fn_match = re.search(
            r"function\s+normalizePageNum\s*\([^)]*\)\s*\{([\s\S]*?)\n\}",
            wb_src,
        )
        self.assertIsNotNone(norm_fn_match, "Missing normalizePageNum() in workbench_helpers.js")
        assert norm_fn_match is not None
        norm_replacements = [
            (_compile_js_regex_literal(pat, flg), rep, "g" in flg)
            for pat, flg, rep in re.findall(
                r'\.replace\(\s*/((?:\\.|\[(?:\\.|[^\]])*\]|[^/\n])+)/([a-z]*)\s*,\s*"([^"]*)"\s*\)',
                norm_fn_match.group(1),
            )
        ]
        self.assertGreaterEqual(len(norm_replacements), 4)

        def _py_normalize_page_num(raw: str) -> str:
            val = raw.strip()
            for rx, rep, is_global in norm_replacements:
                val = rx.sub(rep, val, count=0 if is_global else 1)
            return val.strip()

        # Extract prefixedRoman regex from formatPageLocator()
        prefixed_roman_match = re.search(
            r"const\s+prefixedRoman\s*=\s*clean\.match\(\s*/((?:\\.|\[(?:\\.|[^\]])*\]|[^/\n])+)/([a-z]*)\s*\)",
            wb_src,
        )
        self.assertIsNotNone(
            prefixed_roman_match,
            "Missing prefixedRoman regex in formatPageLocator() of workbench_helpers.js",
        )
        assert prefixed_roman_match is not None
        prefixed_roman_re = _compile_js_regex_literal(
            prefixed_roman_match.group(1), prefixed_roman_match.group(2)
        )

        # (a) '---- page 20 (printed pages 310-312) ----': "pages" must match before "pp?"
        m_pages_banner = page_banner_re.fullmatch("---- page 20 (printed pages 310-312) ----")
        self.assertIsNotNone(m_pages_banner)
        assert m_pages_banner is not None
        self.assertEqual((m_pages_banner.group(1), m_pages_banner.group(2)), ("20", "310-312"))
        m_pages_inline = page_banner_inline_re.search(
            "Header\n---- page 20 (printed pages 310-312) ----\nBody"
        )
        self.assertIsNotNone(m_pages_inline)
        assert m_pages_inline is not None
        self.assertEqual((m_pages_inline.group(1), m_pages_inline.group(2)), ("20", "310-312"))
        m_printed_inline = printed_inline_re.search("---- page 20 (printed pages 310-312) ----")
        self.assertIsNotNone(m_printed_inline)
        assert m_printed_inline is not None
        self.assertEqual(m_printed_inline.group(1), "310-312")
        self.assertEqual(_py_normalize_page_num("printed pages 310-312"), "310-312")
        self.assertEqual(_py_normalize_page_num("pages 310-312"), "310-312")
        m_hit = numbered_hit_re.match("1. Earman 1989 (printed pages 310-312): Hole argument.")
        self.assertIsNotNone(m_hit)
        assert m_hit is not None
        self.assertEqual(_py_normalize_page_num(m_hit.group(1)), "310-312")

        # (b) '--- page 3 (printed pp. xii-xiv) ---': strips "pp." cleanly and validates roman range
        m_roman_banner = page_banner_re.fullmatch("--- page 3 (printed pp. xii-xiv) ---")
        self.assertIsNotNone(m_roman_banner)
        assert m_roman_banner is not None
        self.assertEqual((m_roman_banner.group(1), m_roman_banner.group(2)), ("3", "xii-xiv"))
        m_roman_inline = page_banner_inline_re.search("--- page 3 (printed pp. xii-xiv) ---")
        self.assertIsNotNone(m_roman_inline)
        assert m_roman_inline is not None
        self.assertEqual((m_roman_inline.group(1), m_roman_inline.group(2)), ("3", "xii-xiv"))
        self.assertEqual(_py_normalize_page_num(m_roman_banner.group(2)), "xii-xiv")
        self.assertIsNotNone(strict_roman_re.fullmatch("xii"))
        self.assertIsNotNone(strict_roman_re.fullmatch("xiv"))

        # (c) '[printed pp. xii-xiv]' and 'printed pages xii-xiv'
        m_br_prefix = bracket_prefix_re.match("[printed pp. xii-xiv] Preface text.")
        self.assertIsNotNone(m_br_prefix)
        assert m_br_prefix is not None
        self.assertEqual(m_br_prefix.group(1), "pp. xii-xiv")
        m_br_inline = bracket_inline_re.search("See [printed pp. xii-xiv] in preface.")
        self.assertIsNotNone(m_br_inline)
        assert m_br_inline is not None
        self.assertEqual(m_br_inline.group(1), "pp. xii-xiv")
        for roman_loc in ("pp. xii-xiv", "pages xii-xiv"):
            m_pref_rom = prefixed_roman_re.fullmatch(roman_loc)
            self.assertIsNotNone(m_pref_rom, f"Expected prefixedRoman to match {roman_loc!r}")
            assert m_pref_rom is not None
            self.assertEqual((m_pref_rom.group(1), m_pref_rom.group(2)), ("xii", "xiv"))

        # (d) Non-page '[pi]' / 'pi' / 'pm' must NOT match as p + roman numeral
        self.assertIsNone(bracket_prefix_re.match("[pi] Constant in geometry."))
        self.assertIsNone(bracket_inline_re.search("Angle [pi] radians."))
        self.assertIsNone(bracket_inline_re.search("Angle [printed pi] radians."))
        self.assertIsNone(prefixed_roman_re.fullmatch("pi"))
        self.assertIsNone(prefixed_roman_re.fullmatch("pm"))
        self.assertEqual(_py_normalize_page_num("pi"), "pi")
        self.assertEqual(_py_normalize_page_num("pm"), "pm")

        # (e) Extract parseNumericLocatorBounds / parseRomanLocatorBounds regexes and verify mergePageLocators
        num_bounds_fn = re.search(
            r"function\s+parseNumericLocatorBounds\s*\([^)]*\)\s*\{([\s\S]*?)\n\}",
            wb_src,
        )
        self.assertIsNotNone(
            num_bounds_fn, "Missing parseNumericLocatorBounds() in workbench_helpers.js"
        )
        assert num_bounds_fn is not None
        num_bounds_rx = re.search(
            r"\.match\(\s*/((?:\\.|\[(?:\\.|[^\]])*\]|[^/\n])+)/([a-z]*)\s*\)",
            num_bounds_fn.group(1),
        )
        self.assertIsNotNone(num_bounds_rx)
        assert num_bounds_rx is not None
        numeric_bounds_re = _compile_js_regex_literal(
            num_bounds_rx.group(1), num_bounds_rx.group(2)
        )

        rom_bounds_fn = re.search(
            r"function\s+parseRomanLocatorBounds\s*\([^)]*\)\s*\{([\s\S]*?)\n\}",
            wb_src,
        )
        self.assertIsNotNone(
            rom_bounds_fn, "Missing parseRomanLocatorBounds() in workbench_helpers.js"
        )
        assert rom_bounds_fn is not None
        rom_bounds_rx = re.search(
            r"\.match\(\s*/((?:\\.|\[(?:\\.|[^\]])*\]|[^/\n])+)/([a-z]*)\s*\)",
            rom_bounds_fn.group(1),
        )
        self.assertIsNotNone(rom_bounds_rx)
        assert rom_bounds_rx is not None
        roman_bounds_re = _compile_js_regex_literal(
            rom_bounds_rx.group(1), rom_bounds_rx.group(2)
        )

        roman_vals = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}

        def _py_roman_to_int(s: str) -> int:
            s_low = s.lower()
            total = 0
            for idx_r, ch_r in enumerate(s_low):
                cur = roman_vals.get(ch_r, 0)
                nxt = roman_vals.get(s_low[idx_r + 1], 0) if idx_r + 1 < len(s_low) else 0
                total += -cur if cur < nxt else cur
            return total

        def _py_is_strict_roman_range(raw: str) -> bool:
            m_rr = re.match(
                r"^([ivxlcdm]+)(?:\s*[-\u2013\u2014]\s*([ivxlcdm]+))?$",
                raw,
                re.IGNORECASE,
            )
            return bool(
                m_rr
                and strict_roman_re.fullmatch(m_rr.group(1))
                and (not m_rr.group(2) or strict_roman_re.fullmatch(m_rr.group(2)))
            )

        def _py_format_page_locator(raw: str | None) -> str:
            clean = re.sub(r"\s+", " ", ("" if raw is None else str(raw)).strip())
            if not clean:
                return ""
            had_printed = bool(re.match(r"^printed(?:\s*[:#]\s*|\s+)", clean, re.IGNORECASE))
            if had_printed:
                rest = re.sub(
                    r"^printed(?:\s*[:#]\s*|\s+)", "", clean, count=1, flags=re.IGNORECASE
                ).strip()
                rom_pref = re.match(
                    r"^(?:pages?\s+|pp?(?:\.\s*|\s+))([ivxlcdm]+(?:\s*[-\u2013\u2014]\s*[ivxlcdm]+)?)$",
                    rest,
                    re.IGNORECASE,
                )
                if (
                    re.fullmatch(
                        r"(?:pages?\s+|pp?\.?\s*)?\d+(?:\s*[-\u2013\u2014]\s*\d+)?",
                        rest,
                        re.IGNORECASE,
                    )
                    or (rom_pref and _py_is_strict_roman_range(rom_pref.group(1)))
                    or _py_is_strict_roman_range(rest)
                ):
                    clean = rest
            wp = re.fullmatch(
                r"pages?\s+(\d+)(?:\s*[-\u2013\u2014]\s*(\d+))?", clean, re.IGNORECASE
            )
            if wp:
                return (
                    f"pp. {wp.group(1)}-{wp.group(2)}"
                    if wp.group(2) and wp.group(2) != wp.group(1)
                    else f"p. {wp.group(1)}"
                )
            if re.fullmatch(r"\d+", clean):
                return f"p. {clean}"
            if had_printed:
                br = re.fullmatch(
                    r"([ivxlcdm]+)(?:\s*[-\u2013\u2014]\s*([ivxlcdm]+))?",
                    clean,
                    re.IGNORECASE,
                )
                if (
                    br
                    and strict_roman_re.fullmatch(br.group(1))
                    and (not br.group(2) or strict_roman_re.fullmatch(br.group(2)))
                ):
                    st_r, en_r = br.group(1).lower(), (br.group(2) or "").lower()
                    return f"pp. {st_r}-{en_r}" if en_r and en_r != st_r else f"p. {st_r}"
            brg = re.fullmatch(r"(\d+)\s*[-\u2013\u2014]\s*(\d+)", clean)
            if brg:
                return (
                    f"p. {brg.group(1)}"
                    if brg.group(1) == brg.group(2)
                    else f"pp. {brg.group(1)}-{brg.group(2)}"
                )
            pf = re.fullmatch(
                r"pp?\.?\s*(\d+)(?:\s*[-\u2013\u2014]\s*(\d+))?", clean, re.IGNORECASE
            )
            if pf:
                return (
                    f"pp. {pf.group(1)}-{pf.group(2)}"
                    if pf.group(2) and pf.group(2) != pf.group(1)
                    else f"p. {pf.group(1)}"
                )
            pfr = prefixed_roman_re.fullmatch(clean)
            if (
                pfr
                and strict_roman_re.fullmatch(pfr.group(1))
                and (not pfr.group(2) or strict_roman_re.fullmatch(pfr.group(2)))
            ):
                st_r, en_r = pfr.group(1).lower(), (pfr.group(2) or "").lower()
                return f"pp. {st_r}-{en_r}" if en_r and en_r != st_r else f"p. {st_r}"
            return clean

        def _py_merge_page_locators(loc_a: str | None, loc_b: str | None) -> str:
            a_clean = _py_format_page_locator(loc_a)
            b_clean = _py_format_page_locator(loc_b)
            if not a_clean:
                return b_clean
            if not b_clean:
                return a_clean
            if a_clean == b_clean:
                return a_clean
            na = numeric_bounds_re.fullmatch(a_clean)
            nb = numeric_bounds_re.fullmatch(b_clean)
            if na and nb:
                a1, a2 = int(na.group(1)), int(na.group(2) or na.group(1))
                b1, b2 = int(nb.group(1)), int(nb.group(2) or nb.group(1))
                lo = min(a1, a2, b1, b2)
                hi = max(a1, a2, b1, b2)
                return f"p. {lo}" if lo == hi else f"pp. {lo}-{hi}"
            ra = roman_bounds_re.fullmatch(a_clean)
            rb = roman_bounds_re.fullmatch(b_clean)
            if ra and rb:
                ra1, ra2 = ra.group(1).lower(), (ra.group(2) or ra.group(1)).lower()
                rb1, rb2 = rb.group(1).lower(), (rb.group(2) or rb.group(1)).lower()
                if all(strict_roman_re.fullmatch(tok) for tok in (ra1, ra2, rb1, rb2)):
                    pts_a = sorted(
                        [(_py_roman_to_int(ra1), ra1), (_py_roman_to_int(ra2), ra2)],
                        key=lambda x: x[0],
                    )
                    pts_b = sorted(
                        [(_py_roman_to_int(rb1), rb1), (_py_roman_to_int(rb2), rb2)],
                        key=lambda x: x[0],
                    )
                    lo_pt = pts_a[0] if pts_a[0][0] <= pts_b[0][0] else pts_b[0]
                    hi_pt = pts_a[1] if pts_a[1][0] >= pts_b[1][0] else pts_b[1]
                    return (
                        f"p. {lo_pt[1]}"
                        if lo_pt[0] == hi_pt[0]
                        else f"pp. {lo_pt[1]}-{hi_pt[1]}"
                    )
            return a_clean

        helpers_test_src = helpers_test_resolved.read_text(encoding="utf-8")
        merge_cases = re.findall(
            r'assert\.equal\(\s*mergePageLocators\(\s*(null|undefined|"(?:[^"\\]|\\.)*")\s*,\s*(null|undefined|"(?:[^"\\]|\\.)*")\s*\)\s*,\s*("(?:[^"\\]|\\.)*")\s*\)',
            helpers_test_src,
        )
        self.assertGreaterEqual(len(merge_cases), 28)
        for raw_a, raw_b, raw_exp in merge_cases:
            val_a = None if raw_a in ("null", "undefined") else json.loads(raw_a)
            val_b = None if raw_b in ("null", "undefined") else json.loads(raw_b)
            expected_merged = json.loads(raw_exp)
            self.assertEqual(
                _py_merge_page_locators(val_a, val_b),
                expected_merged,
                f"mergePageLocators parity mismatch for ({val_a!r}, {val_b!r})",
            )

        # 6. Optional real Node execution when `node` is installed on the host machine
        node_bin = shutil.which("node")
        if node_bin is not None:
            for mod_path in [*app_modules, *test_modules]:
                chk = subprocess.run(
                    [node_bin, "--check", str(mod_path)],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    chk.returncode,
                    0,
                    f"node --check failed on {mod_path.name}:\n{chk.stderr}",
                )
            run_tests = subprocess.run(
                [node_bin, "--test", *[str(p) for p in test_modules]],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                run_tests.returncode,
                0,
                f"node --test failed:\n{run_tests.stdout}\n{run_tests.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
