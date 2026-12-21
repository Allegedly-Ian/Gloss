"""Tests for Red/Yellow/Green frontier accuracy grading, `verify_quote` integration, hash deduplication, and background scheduler."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from typing import Any

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import Database
from gloss.library_mcp import LibraryMCPClient
from gloss.llm import LLMClient
from gloss.scheduler import AccuracyScheduler
from gloss.services import AccuracyService, ReadingService
from tests.helpers import MockLibraryServer, MockLLMServer


class AccuracyAndSchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gloss-acc-test-")
        _, db_path, secrets_path = resolve_data_paths(data_dir=self._tmp.name)
        self.db = Database(db_path)
        self.config = ConfigStore(self.db, secrets_path)
        self.llm = LLMClient(timeout_seconds=10.0)
        self.library = LibraryMCPClient(self.config, timeout_seconds=10.0)
        self.readings = ReadingService(self.db, self.library)
        self.accuracy = AccuracyService(self.db, self.config, self.llm, self.library)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_verify_quote_integration_red_yellow_green_and_hash_deduplication(self) -> None:
        paper = self.db.create_paper(
            title="Hole Argument Exegesis",
            thesis="Leibniz Equivalence is indispensable.",
            init_structure=False,
        )
        sec = self.db.create_section(paper["id"], "1. Earman & Norton", job="Exegesis", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Explain Leibniz Equivalence", init_children=False)

        # Part 1 has an exact >=20-char quote from earman-norton-1987 plus a short <20-char quote ("hole")
        pt1 = self.db.create_part(
            para["id"],
            job="Quote Leibniz Equivalence accurately.",
            draft_text=(
                'In the "hole" story, Earman and Norton state that '
                '"Diffeomorphic models represent the same physical situation." '
                "Substantivalists deny this principle."
            ),
        )
        # Part 2 has a fabricated >=20-char quote not present in the PDF
        pt2 = self.db.create_part(
            para["id"],
            job="Attribute view to Earman.",
            draft_text=(
                'Earman allegedly writes that "Spacetime points vanish whenever observers blink twice."'
            ),
        )
        # Part 3 has an empty draft and must be skipped
        self.db.create_part(para["id"], job="Unwritten conclusion.", draft_text="")

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            prompt = body["contents"][0]["parts"][0]["text"]
            if "Best verification result: NOT_FOUND" in prompt:
                return json.dumps(
                    {
                        "status": "red",
                        "summary": "Direct quotation not found in Earman & Norton (1987).",
                        "rationale": "Automated quote check returned NOT_FOUND against earman-norton-1987.",
                        "citations": [
                            {
                                "source": "Earman & Norton (1987)",
                                "locator": "p. 518",
                                "note": "No such sentence appears on p. 518.",
                            }
                        ],
                    }
                )
            return json.dumps(
                {
                    "status": "green",
                    "summary": "Exact quotation verified on printed p. 518.",
                    "rationale": "Matches attached reading extract page 12 (printed 518) verbatim.",
                    "citations": [
                        {
                            "source": "Earman & Norton (1987)",
                            "locator": "p. 518",
                            "excerpt": "Diffeomorphic models represent the same physical situation.",
                        }
                    ],
                }
            )

        with MockLibraryServer(password="lib-pw") as lib_srv, MockLLMServer(responder=responder) as llm_srv:
            self.config.update_settings(
                {
                    "frontier": {
                        "provider": "gemini",
                        "model": "gemini-2.5-pro",
                        "base_url": llm_srv.base_url,
                    },
                    "api_keys": {"gemini": "gem-frontier-key"},
                    "library_url": lib_srv.base_url,
                    "library_password": "lib-pw",
                }
            )

            # Pull & attach reading at Section scope (cascades down to pt1 & pt2!)
            reading = self.readings.attach_reading(
                paper["id"],
                {
                    "scope_type": "section",
                    "scope_id": sec["id"],
                    "kind": "pages",
                    "doc_id": "earman-norton-1987",
                    "doc_title": "Earman & Norton (1987)",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertIn("printed 518", reading["content_text"])

            # 1. First sweep grades pt1 (green) and pt2 (red), skipping empty pt3
            sweep1 = self.accuracy.sweep_paper(paper["id"], force=False)
            self.assertEqual(sweep1["evaluated_count"], 2)
            self.assertEqual(sweep1["skipped_empty_count"], 1)
            self.assertEqual(sweep1["skipped_unchanged_count"], 0)
            self.assertEqual(sweep1["status_counts"], {"green": 1, "yellow": 0, "red": 1})
            self.assertEqual(len(llm_srv.requests), 2)

            # Confirm verify_quote was called ONLY for the two >=20-char quotes (never for "hole")
            vq_calls = [
                c["rpc"]["params"]["arguments"]["quote"]
                for c in lib_srv.mcp_calls
                if c["rpc"].get("method") == "tools/call"
                and c["rpc"]["params"]["name"] == "verify_quote"
            ]
            self.assertEqual(len(vq_calls), 2)
            self.assertNotIn("hole", vq_calls)

            graded_pt1 = self.db.get_part(pt1["id"])
            graded_pt2 = self.db.get_part(pt2["id"])
            self.assertEqual(graded_pt1["accuracy_status"], "green")
            self.assertFalse(graded_pt1["accuracy_stale"])
            self.assertEqual(graded_pt1["quote_verifications"][0]["best_match"], "exact")
            self.assertEqual(graded_pt2["accuracy_status"], "red")
            self.assertEqual(graded_pt2["quote_verifications"][0]["best_match"], "not_found")
            self.assertEqual(len(self.db.list_part_evaluations(pt1["id"])), 1)

            # 2. Second sweep with unchanged content & readings skips all parts (zero extra LLM billing!)
            sweep2 = self.accuracy.sweep_paper(paper["id"], force=False)
            self.assertEqual(sweep2["evaluated_count"], 0)
            self.assertEqual(sweep2["skipped_unchanged_count"], 2)
            self.assertEqual(len(llm_srv.requests), 2)

            # 3. Refreshing the reading after upstream PDF text updates invalidates hash -> re-grades!
            lib_srv.page_revision = 2
            refreshed = self.readings.refresh_reading(reading["id"])
            self.assertIn("[rev=2]", refreshed["content_text"])
            self.assertTrue(self.db.get_part(pt1["id"])["accuracy_stale"])

            sweep3 = self.accuracy.sweep_paper(paper["id"], force=False)
            self.assertEqual(sweep3["evaluated_count"], 2)
            self.assertEqual(len(llm_srv.requests), 4)
            self.assertEqual(len(self.db.list_part_evaluations(pt1["id"])), 2)

    def test_mid_flight_draft_edit_keeps_part_marked_stale_via_pre_call_hash(self) -> None:
        paper = self.db.create_paper("Mid-flight Edit Safety", init_structure=True)
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
        self.db.update_part(part_id, draft_text="Initial draft before grading.")

        in_llm = threading.Event()
        release_llm = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            in_llm.set()
            release_llm.wait(timeout=5.0)
            return json.dumps(
                {
                    "status": "yellow",
                    "summary": "Needs qualification.",
                    "rationale": "Draft requires sharper modal scope.",
                    "citations": [],
                }
            )

        with MockLLMServer(responder=responder) as llm_srv:
            self.config.update_settings(
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "oai-midflight-key"},
                }
            )

            t = threading.Thread(
                target=lambda: self.accuracy.evaluate_part(part_id, force=False)
            )
            t.start()
            self.assertTrue(in_llm.wait(timeout=5.0))

            # Author edits draft_text while frontier model call is still in flight!
            self.db.update_part(part_id, draft_text="Edited mid-flight draft requiring re-grade.")
            release_llm.set()
            t.join(timeout=5.0)

            after = self.db.get_part(part_id)
            self.assertEqual(after["draft_text"], "Edited mid-flight draft requiring re-grade.")
            self.assertEqual(after["accuracy_status"], "yellow")
            # Because last_graded_hash recorded pre_call_hash, accuracy_stale MUST be True!
            self.assertTrue(after["accuracy_stale"])
            self.assertNotEqual(after["current_grade_hash"], after["last_graded_hash"])

    def test_background_hourly_scheduler_runs_sweeps_and_deduplicates(self) -> None:
        paper = self.db.create_paper("Scheduled Paper", init_structure=True)
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
        self.db.update_part(part_id, draft_text="Spacetime points are individuated metrically.")

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            return json.dumps(
                {
                    "status": "green",
                    "summary": "Sound formulation.",
                    "rationale": "Consistent with Maudlin (1988).",
                    "citations": [],
                }
            )

        with MockLLMServer(responder=responder) as llm_srv:
            self.config.update_settings(
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "oai-sched-key"},
                    "scheduler_enabled": True,
                    "scheduler_interval_seconds": 1,
                }
            )
            scheduler = AccuracyScheduler(self.config, self.accuracy, autostart=True)
            try:
                status0 = scheduler.get_status()
                self.assertTrue(status0["enabled"])
                self.assertIsNotNone(status0["next_run_at"])

                deadline = time.time() + 5.0
                while time.time() < deadline:
                    pt = self.db.get_part(part_id)
                    if pt["accuracy_status"] == "green":
                        break
                    time.sleep(0.1)

                self.assertEqual(self.db.get_part(part_id)["accuracy_status"], "green")
                # Wait across another tick to confirm hash deduplication prevents redundant calls
                time.sleep(1.2)
                self.assertEqual(len(llm_srv.requests), 1)
            finally:
                scheduler.stop()


if __name__ == "__main__":
    unittest.main()
