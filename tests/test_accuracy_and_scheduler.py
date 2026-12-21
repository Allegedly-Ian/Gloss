"""Tests for Red/Yellow/Green frontier accuracy grading, `verify_quote` integration, hash deduplication, and background scheduler."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from typing import Any

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import Database, NotFoundError
from gloss.library_mcp import LibraryConfigError, LibraryMCPClient, LibraryToolError
from gloss.llm import LLMClient, LLMUpstreamError
from gloss.scheduler import AccuracyScheduler
from gloss.services import (
    AccuracyService,
    OutlineParserService,
    PartStructureService,
    ReadingService,
    extract_scholarly_terms,
)
from tests.helpers import MockLibraryServer, MockLLMServer, build_authentic_wave1_data_dir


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

    def test_force_regrade_and_graceful_degradation_when_library_unreachable_and_overlapping_sweeps(
        self,
    ) -> None:
        paper = self.db.create_paper("Resilience Paper", init_structure=True)
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
        self.db.update_part(
            part_id,
            draft_text=(
                'Earman writes that "Diffeomorphic models represent the same physical situation." '
                "Substantivalism rejects this identification."
            ),
        )
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="paper",
            scope_id=paper["id"],
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            kind="pages",
            locator="p. 518",
            content_text="--- page 12 (printed 518) ---\nDiffeomorphic models represent the same physical situation.",
        )

        # Configure library_url to a closed local port after shutting down MockLibraryServer
        with MockLibraryServer(password="offline-pw") as temp_lib:
            closed_lib_url = temp_lib.base_url

        prompts_seen: list[str] = []

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            user_msg = body["messages"][1]["content"]
            prompts_seen.append(user_msg)
            return json.dumps(
                {
                    "status": "yellow",
                    "summary": "Graded using cached extract while Library offline.",
                    "rationale": "Cached extract supports quote even though live verify_quote errored.",
                    "citations": [{"source": "Earman & Norton (1987)", "locator": "p. 518"}],
                }
            )

        with MockLLMServer(responder=responder) as llm_srv:
            self.config.update_settings(
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "oai-offline-lib-key"},
                    "library_url": closed_lib_url,
                    "library_password": "offline-pw",
                }
            )

            # 1. Library is unreachable during verify_quote -> degrades to match_type="error" without failing
            first = self.accuracy.sweep_paper(paper["id"], force=False)
            self.assertEqual(first["evaluated_count"], 1)
            graded_part = self.db.get_part(part_id)
            self.assertEqual(graded_part["accuracy_status"], "yellow")
            self.assertEqual(len(graded_part["quote_verifications"]), 1)
            self.assertEqual(graded_part["quote_verifications"][0]["best_match"], "error")
            self.assertIn("Best verification result: ERROR", prompts_seen[0])

            # 2. Unchanged sweep with force=False skips; sweep with force=True re-grades and logs a 2nd run
            skipped = self.accuracy.sweep_paper(paper["id"], force=False)
            self.assertEqual(skipped["evaluated_count"], 0)
            self.assertEqual(skipped["skipped_unchanged_count"], 1)

            forced = self.accuracy.sweep_paper(paper["id"], force=True)
            self.assertEqual(forced["evaluated_count"], 1)
            self.assertEqual(len(self.db.list_part_evaluations(part_id)), 2)

        # 3. Overlapping scheduler sweeps keep scheduler.get_status()["running"] == True until all finish
        call_count = 0
        first_entered = threading.Event()
        release_first = threading.Event()
        second_entered = threading.Event()
        release_second = threading.Event()

        def blocking_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                first_entered.set()
                release_first.wait(timeout=5.0)
            else:
                second_entered.set()
                release_second.wait(timeout=5.0)
            return json.dumps(
                {
                    "status": "green",
                    "summary": f"Run {call_count}",
                    "rationale": "Concurrent sweep test.",
                    "citations": [],
                }
            )

        with MockLLMServer(responder=blocking_responder) as llm_srv2:
            self.config.update_settings(
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv2.base_url},
                    "library_url": "",
                    "library_password": "",
                    "scheduler_enabled": False,
                }
            )
            scheduler = AccuracyScheduler(self.config, self.accuracy, autostart=False)
            t1 = threading.Thread(target=lambda: scheduler.run_now(force=True))
            t2 = threading.Thread(target=lambda: scheduler.run_now(force=True))
            t1.start()
            self.assertTrue(first_entered.wait(timeout=5.0))

            # Start second overlapping run_now while first is still active
            t2.start()
            time.sleep(0.05)
            self.assertTrue(scheduler.get_status()["running"])

            # Finish first sweep; second sweep now enters LLM — running MUST still be True!
            release_first.set()
            t1.join(timeout=5.0)
            self.assertTrue(second_entered.wait(timeout=5.0))
            self.assertTrue(scheduler.get_status()["running"])

            release_second.set()
            t2.join(timeout=5.0)
            self.assertFalse(scheduler.get_status()["running"])

    def test_suggest_readings_extracts_scholarly_terms_marks_already_attached_and_degrades_on_concordance_error(
        self,
    ) -> None:
        paper = self.db.create_paper(
            title="Spacetime Substantivalism and Metric Essentialism",
            thesis="Metric essentialism resists the hole argument without bare haecceities.",
            init_structure=False,
        )
        sec = self.db.create_section(
            paper["id"],
            "1. The Hole Argument and Leibniz Equivalence",
            job="Contrast manifold substantivalism with Maudlin's metric essentialism.",
            init_children=False,
        )
        para = self.db.create_paragraph(
            sec["id"],
            job="Explain how diffeomorphic models threaten substantivalist determinism.",
            init_children=False,
        )
        pt = self.db.create_part(
            para["id"],
            job="State Leibniz Equivalence and contrast manifold substantivalism with metric essentialism.",
            draft_text="Diffeomorphic models shift metric relations across spacetime points.",
        )

        # 1. Missing part raises NotFoundError (404); unconfigured Library raises LibraryConfigError (400)
        with self.assertRaises(NotFoundError):
            self.readings.suggest_readings_for_part(999999)
        with self.assertRaises(LibraryConfigError):
            self.readings.suggest_readings_for_part(pt["id"])

        # Verify scholarly term extraction ignores writing stopwords and prioritizes domain vocabulary
        ctx = self.db.get_part_context(pt["id"])
        q_auto, terms_auto, conc_auto = extract_scholarly_terms(ctx)
        self.assertTrue(q_auto)
        lowered_terms = [t.lower() for t in terms_auto]
        self.assertNotIn("state", lowered_terms)
        self.assertNotIn("contrast", lowered_terms)
        self.assertTrue(
            any(tok in lowered_terms for tok in ("substantivalism", "essentialism", "diffeomorphic", "leibniz"))
        )
        self.assertTrue(conc_auto)

        # Explicit query & terms overrides
        q_ov, terms_ov, conc_ov = extract_scholarly_terms(
            ctx,
            extra_query="Leibniz Equivalence",
            extra_terms=["diffeomorphism", "haecceitism"],
        )
        self.assertEqual(q_ov, "Leibniz Equivalence")
        self.assertEqual(terms_ov, ["diffeomorphism", "haecceitism"])
        self.assertEqual(conc_ov, "diffeomorphism haecceitism")

        with MockLibraryServer(password="suggest-pw") as lib_srv:
            self.config.update_settings(
                {
                    "library_url": lib_srv.base_url,
                    "library_password": "suggest-pw",
                }
            )

            # Attach earman-norton-1987 page 12 (printed 518) at Section scope so it cascades to pt
            self.readings.attach_reading(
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

            # Confirm SQLite write lock is NOT held across MCP network calls
            in_search = threading.Event()
            release_search = threading.Event()

            def search_gate(tool_name: str, args: dict[str, Any]) -> str | None:
                if tool_name == "search":
                    in_search.set()
                    release_search.wait(timeout=5.0)
                return None

            lib_srv.tool_hook = search_gate
            result_box: dict[str, Any] = {}

            def run_suggest() -> None:
                result_box["res"] = self.readings.suggest_readings_for_part(pt["id"])

            worker = threading.Thread(target=run_suggest)
            worker.start()
            self.assertTrue(in_search.wait(timeout=5.0))
            # Concurrent SQLite write while MCP search is in flight MUST succeed without lock timeout!
            self.db.update_part(pt["id"], example_text="Concurrent write succeeded while MCP in flight.")
            release_search.set()
            worker.join(timeout=5.0)
            lib_srv.tool_hook = None

            res = result_box["res"]
            self.assertEqual(res["part_id"], pt["id"])
            self.assertEqual(res["warnings"], [])
            self.assertIn("earman-norton-1987", res["attached_doc_ids"])
            self.assertIn("earman-norton-1987", res["searched_doc_ids"])
            self.assertIn("maudlin-1988", res["searched_doc_ids"])

            earman_suggs = [s for s in res["suggestions"] if s["doc_id"] == "earman-norton-1987"]
            maudlin_suggs = [s for s in res["suggestions"] if s["doc_id"] == "maudlin-1988"]
            self.assertTrue(earman_suggs)
            self.assertTrue(maudlin_suggs)
            self.assertTrue(all(s["already_attached"] for s in earman_suggs))
            self.assertTrue(all("section" in s["attached_scopes"] for s in earman_suggs))
            self.assertTrue(all(not s["already_attached"] for s in maudlin_suggs))

            # Attach one unattached Maudlin suggestion directly using its `attach_payload`
            chosen = maudlin_suggs[0]
            attached = self.readings.attach_reading(
                paper["id"],
                {
                    **chosen["attach_payload"],
                    "scope_type": "part",
                    "scope_id": pt["id"],
                },
            )
            self.assertEqual(attached["doc_id"], "maudlin-1988")
            self.assertEqual(attached["scope_type"], "part")

            # After attaching, maudlin-1988 suggestions are now flagged already_attached=True
            res_after = self.readings.suggest_readings_for_part(pt["id"])
            maudlin_after = [s for s in res_after["suggestions"] if s["doc_id"] == "maudlin-1988"]
            self.assertTrue(maudlin_after)
            self.assertTrue(all(s["already_attached"] for s in maudlin_after))

            # Non-fatal graceful degradation when concordance errors on one doc
            lib_srv.fail_concordance_docs = {"maudlin-1988"}
            res_degraded = self.readings.suggest_readings_for_part(pt["id"])
            self.assertEqual(len(res_degraded["warnings"]), 1)
            self.assertEqual(res_degraded["warnings"][0]["stage"], "concordance")
            self.assertEqual(res_degraded["warnings"][0]["doc_id"], "maudlin-1988")
            # Search hits + earman-norton-1987 concordance still returned cleanly
            self.assertTrue(any(s["doc_id"] == "earman-norton-1987" for s in res_degraded["suggestions"]))

    def test_verify_part_quotes_zero_llm_calls_preserves_accuracy_and_guards_mid_flight_races(
        self,
    ) -> None:
        paper = self.db.create_paper(title="Zero-LLM Quote Verification", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. Quotes", job="Check quotes", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Verify quotes", init_children=False)
        draft_with_quotes = (
            'In the "hole" story, Earman writes '
            '"Diffeomorphic models represent the same physical situation." '
            'He also notes "Diffeomorphic models represent a near physical situation." '
            'Yet nobody wrote "Spacetime points vanish whenever observers blink twice."'
        )
        pt = self.db.create_part(para["id"], job="Quote primary texts.", draft_text=draft_with_quotes)

        # 1. Missing part -> NotFoundError
        with self.assertRaises(NotFoundError):
            self.accuracy.verify_part_quotes(999999)

        # 2. No attached docs and no doc_id -> unverified badges with zero LLM and zero MCP calls
        unattached_res = self.accuracy.verify_part_quotes(pt["id"])
        self.assertEqual(unattached_res["quote_count"], 3)
        self.assertTrue(unattached_res["persisted"])
        self.assertFalse(unattached_res["stale"])
        self.assertEqual(unattached_res["status_counts"]["unverified"], 3)
        self.assertTrue(unattached_res["warning"])
        self.assertEqual(unattached_res["part"]["accuracy_status"], "ungraded")
        self.assertEqual(unattached_res["part"]["last_graded_hash"], "")

        # 3. With NO LLM API keys configured, configure Library and attach earman-norton-1987
        with MockLibraryServer(password="vq-pw") as lib_srv:
            self.config.update_settings(
                {
                    "library_url": lib_srv.base_url,
                    "library_password": "vq-pw",
                }
            )
            self.readings.attach_reading(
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

            # Seed an existing frontier accuracy grade so we can prove verify-quotes NEVER mutates it!
            pre_ctx = self.db.get_part_context(pt["id"])
            pre_hash = pre_ctx["part"]["current_grade_hash"]
            self.db.record_accuracy_evaluation(
                paper_id=paper["id"],
                part_id=pt["id"],
                graded_hash=pre_hash,
                draft_snapshot=draft_with_quotes,
                job_snapshot=pt["job"],
                provider="openai",
                model="gpt-4.1",
                status="green",
                summary="Prior frontier verdict",
                rationale="Prior rationale",
                citations=[],
                quote_verifications=[],
                trigger_source="manual_part",
            )
            before_pt = self.db.get_part(pt["id"])
            self.assertEqual(before_pt["accuracy_status"], "green")
            self.assertEqual(before_pt["last_graded_hash"], pre_hash)

            # Run verify_part_quotes with ZERO LLM keys configured!
            vq_res = self.accuracy.verify_part_quotes(pt["id"])
            self.assertEqual(vq_res["quote_count"], 3)
            self.assertFalse(vq_res["stale"])
            self.assertTrue(vq_res["persisted"])
            self.assertIsNotNone(vq_res["quote_verified_at"])
            self.assertEqual(
                [q["best_match"] for q in vq_res["quote_verifications"]],
                ["exact", "near", "not_found"],
            )
            # Confirm short <20-char quote ("hole") was NOT sent to verify_quote
            sent_quotes = [
                c["rpc"]["params"]["arguments"]["quote"]
                for c in lib_srv.mcp_calls
                if c["rpc"].get("method") == "tools/call"
                and c["rpc"]["params"]["name"] == "verify_quote"
            ]
            self.assertEqual(len(sent_quotes), 3)
            self.assertNotIn("hole", sent_quotes)

            # Verify accuracy_status & last_graded_hash were NEVER mutated!
            after_pt = self.db.get_part(pt["id"])
            self.assertEqual(after_pt["accuracy_status"], "green")
            self.assertEqual(after_pt["last_graded_hash"], pre_hash)
            self.assertFalse(after_pt["accuracy_stale"])
            self.assertEqual(after_pt["quote_verified_at"], vq_res["quote_verified_at"])

            # 4. Explicit optional `doc_id` verifies against an unattached Library doc (maudlin-1988)
            pt_m = self.db.create_part(
                para["id"],
                job="Quote Maudlin.",
                draft_text=(
                    'Maudlin holds that "spacetime points bear their spatiotemporal '
                    'metric relations essentially rather than accidentally."'
                ),
            )
            m_res = self.accuracy.verify_part_quotes(pt_m["id"], doc_id="maudlin-1988")
            self.assertEqual(m_res["quote_verifications"][0]["best_match"], "exact")
            self.assertEqual(m_res["quote_verifications"][0]["matched_doc_id"], "maudlin-1988")
            self.assertEqual(m_res["quote_verifications"][0]["page"], "86")

            # 5. Mid-flight draft EDIT guard: stale badges must NOT overwrite stored verifications
            in_vq = threading.Event()
            release_vq = threading.Event()

            def vq_gate(tool_name: str, args: dict[str, Any]) -> str | None:
                if tool_name == "verify_quote":
                    in_vq.set()
                    release_vq.wait(timeout=5.0)
                return None

            lib_srv.tool_hook = vq_gate
            prior_verified_at = after_pt["quote_verified_at"]
            race_box: dict[str, Any] = {}

            def run_vq_edit() -> None:
                race_box["res"] = self.accuracy.verify_part_quotes(pt["id"])

            t_edit = threading.Thread(target=run_vq_edit)
            t_edit.start()
            self.assertTrue(in_vq.wait(timeout=5.0))
            self.db.update_part(pt["id"], draft_text='Edited mid-flight without old quotes.')
            release_vq.set()
            t_edit.join(timeout=5.0)

            self.assertTrue(race_box["res"]["stale"])
            self.assertFalse(race_box["res"]["persisted"])
            self.assertEqual(self.db.get_part(pt["id"])["quote_verified_at"], prior_verified_at)

            # 6. Mid-flight draft CLEAR guard: clearing draft mid-flight must NOT restore stale badges!
            in_vq.clear()
            release_vq.clear()
            self.db.update_part(pt["id"], draft_text=draft_with_quotes)
            clear_box: dict[str, Any] = {}

            def run_vq_clear() -> None:
                clear_box["res"] = self.accuracy.verify_part_quotes(pt["id"])

            t_clear = threading.Thread(target=run_vq_clear)
            t_clear.start()
            self.assertTrue(in_vq.wait(timeout=5.0))
            self.db.update_part(pt["id"], draft_text="")
            release_vq.set()
            t_clear.join(timeout=5.0)
            lib_srv.tool_hook = None

            self.assertTrue(clear_box["res"]["stale"])
            self.assertFalse(clear_box["res"]["persisted"])
            cleared_pt = self.db.get_part(pt["id"])
            self.assertEqual(cleared_pt["quote_verifications"], [])
            self.assertIsNone(cleared_pt["quote_verified_at"])

    def test_secret_redaction_across_degraded_services_sqlite_and_scheduler_loop(self) -> None:
        api_key_oai = "mock-oai-cred-degraded-1111"
        api_key_gem = "mock-gem-cred-degraded-2222"
        lib_pw = "pw-degraded-secret-3333"
        lib_bearer = "bearer-degraded-secret-4444"
        all_secrets = (api_key_oai, api_key_gem, lib_pw, lib_bearer)

        self.config.update_settings(
            {
                "fast": {"provider": "openai", "model": "gpt-4.1-mini"},
                "frontier": {"provider": "gemini", "model": "gemini-2.5-pro"},
                "api_keys": {"openai": api_key_oai, "gemini": api_key_gem},
                "library_url": "http://127.0.0.1:9",
                "library_password": lib_pw,
                "library_bearer_token": lib_bearer,
            }
        )
        paper = self.db.create_paper("Secret Redaction Paper", init_structure=True)
        sec_id = paper["sections"][0]["id"]
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
        self.db.update_part(
            part_id,
            draft_text='Earman writes "Diffeomorphic models represent the same physical situation."',
        )
        self.db.create_reading(
            paper_id=paper["id"],
            scope_type="section",
            scope_id=sec_id,
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            kind="pages",
            locator="p. 518",
            content_text="Diffeomorphic models.",
        )

        secret_blob = f"leak({api_key_oai}, {api_key_gem}, {lib_pw}, {lib_bearer})"

        # 1. ReadingService.suggest_readings_for_part degraded warnings (search + concordance)
        orig_search = self.library.search
        orig_conc = self.library.concordance
        self.library.search = lambda *a, **kw: (_ for _ in ()).throw(LibraryToolError(f"search {secret_blob}"))  # type: ignore[method-assign]
        self.library.concordance = lambda *a, **kw: (_ for _ in ()).throw(LibraryToolError(f"conc {secret_blob}"))  # type: ignore[method-assign]
        try:
            sugg = self.readings.suggest_readings_for_part(part_id)
        finally:
            self.library.search = orig_search  # type: ignore[method-assign]
            self.library.concordance = orig_conc  # type: ignore[method-assign]
        sugg_dump = json.dumps(sugg)
        self.assertEqual(len(sugg["warnings"]), 2)
        for sec in all_secrets:
            self.assertNotIn(sec, sugg_dump)
        self.assertIn("[REDACTED]", sugg_dump)

        # 2. AccuracyService.verify_part_quotes / _verify_quotes_against_docs + persisted SQLite detail
        orig_vq = self.library.verify_quote
        self.library.verify_quote = lambda *a, **kw: (_ for _ in ()).throw(LibraryToolError(f"vq {secret_blob}"))  # type: ignore[method-assign]
        try:
            vq_res = self.accuracy.verify_part_quotes(part_id)
        finally:
            self.library.verify_quote = orig_vq  # type: ignore[method-assign]
        vq_dump = json.dumps(vq_res)
        for sec in all_secrets:
            self.assertNotIn(sec, vq_dump)
        self.assertIn("[REDACTED]", vq_dump)
        with self.db.read_conn() as conn:
            raw_db_qvs = conn.execute(
                "SELECT quote_verifications FROM parts WHERE id = ?", (part_id,)
            ).fetchone()["quote_verifications"]
        for sec in all_secrets:
            self.assertNotIn(sec, raw_db_qvs)
        self.assertIn("[REDACTED]", raw_db_qvs)

        # 3. AccuracyService._sweep_paper_unlocked (via sweep_all_papers) errors
        orig_eval = self.accuracy.evaluate_part
        self.accuracy.evaluate_part = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError(f"sweep {secret_blob}"))  # type: ignore[method-assign]
        try:
            sweep_res = self.accuracy.sweep_all_papers(force=True, trigger_source="scheduler")
        finally:
            self.accuracy.evaluate_part = orig_eval  # type: ignore[method-assign]
        sweep_dump = json.dumps(sweep_res)
        self.assertEqual(len(sweep_res["errors"]), 1)
        for sec in all_secrets:
            self.assertNotIn(sec, sweep_dump)
        self.assertIn("[REDACTED]", sweep_dump)

        # 4. PartStructureService.insert_bridge & OutlineParserService.parse_paper_outline degraded warnings
        part_struct = PartStructureService(self.db, self.config, self.llm)
        outline_parser = OutlineParserService(self.db, self.config, self.llm)
        orig_gen = self.llm.generate_json
        self.llm.generate_json = lambda *a, **kw: (_ for _ in ()).throw(LLMUpstreamError(f"llm {secret_blob}"))  # type: ignore[method-assign]
        try:
            br_res = part_struct.insert_bridge(part_id, placement="after", use_ai=True)
            po_res = outline_parser.parse_paper_outline(
                paper["id"],
                raw_text="I. Section One\n  - First note.",
                mode="auto",
                apply=False,
            )
        finally:
            self.llm.generate_json = orig_gen  # type: ignore[method-assign]
        for degraded_dump in (json.dumps(br_res), json.dumps(po_res)):
            for sec in all_secrets:
                self.assertNotIn(sec, degraded_dump)
            self.assertIn("[REDACTED]", degraded_dump)

        # 5. AccuracyScheduler._loop error summary redaction
        self.config.update_settings({"scheduler_enabled": True, "scheduler_interval_seconds": 1})
        orig_sweep_all = self.accuracy.sweep_all_papers
        hit_err = threading.Event()

        def exploding_sweep_all(*a: Any, **kw: Any) -> Any:
            hit_err.set()
            raise RuntimeError(f"loop {secret_blob}")

        self.accuracy.sweep_all_papers = exploding_sweep_all  # type: ignore[method-assign]
        scheduler = AccuracyScheduler(self.config, self.accuracy, autostart=True)
        try:
            self.assertTrue(hit_err.wait(timeout=5.0))
            deadline = time.time() + 3.0
            summary: dict[str, Any] | None = None
            while time.time() < deadline:
                summary = scheduler.get_status().get("last_run_summary")
                if isinstance(summary, dict) and "error" in summary:
                    break
                time.sleep(0.05)
            self.assertIsInstance(summary, dict)
            assert summary is not None
            err_text = str(summary.get("error") or "")
            for sec in all_secrets:
                self.assertNotIn(sec, err_text)
            self.assertIn("[REDACTED]", err_text)
        finally:
            scheduler.stop()
            self.accuracy.sweep_all_papers = orig_sweep_all  # type: ignore[method-assign]

    def test_adversarial_oauth_token_redaction_in_persisted_sqlite_quotes_and_wave1_sweep_dedup(
        self,
    ) -> None:
        lib_pw = "pw-oauth-adv-7001"
        oai_key = "mock-oai-cred-oauth-adv-7002"
        gem_key = "mock-gem-cred-oauth-adv-7003"

        def llm_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> str:
            return json.dumps(
                {
                    "status": "yellow",
                    "summary": "Evaluated cleanly after quote scrubbing.",
                    "rationale": "Checked quote verification output.",
                    "citations": [{"source": "Earman & Norton (1987)", "locator": "p. 518"}],
                }
            )

        with (
            MockLibraryServer(password=lib_pw) as lib_srv,
            MockLLMServer(responder=llm_responder) as llm_srv,
        ):
            self.config.update_settings(
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": oai_key, "gemini": gem_key},
                    "library_url": lib_srv.base_url,
                    "library_password": lib_pw,
                }
            )
            # Perform live OAuth 2.1 + PKCE login so access_token and refresh_token are stored in secrets.json
            conn_info = self.library.connect_and_verify()
            self.assertTrue(conn_info["connected"])
            oauth_sess = self.config.get_library_credentials()["oauth_session"]
            access_tok = oauth_sess["access_token"]
            refresh_tok = oauth_sess["refresh_token"]
            all_secrets = (lib_pw, oai_key, gem_key, access_tok, refresh_tok)

            paper = self.db.create_paper("OAuth Quote Scrub Paper", init_structure=True)
            sec_id = paper["sections"][0]["id"]
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
            self.db.update_part(
                part_id,
                draft_text='Earman states "Diffeomorphic models represent the same physical situation."',
            )
            self.db.create_reading(
                paper_id=paper["id"],
                scope_type="section",
                scope_id=sec_id,
                doc_id="earman-norton-1987",
                doc_title="Earman & Norton (1987)",
                kind="pages",
                locator="p. 518",
                content_text="Diffeomorphic models represent the same physical situation.",
            )

            # Have MockLibraryServer return a non-error verify_quote JSON detail echoing ALL secrets + OAuth tokens!
            def leaky_verify_hook(tool_name: str, args: dict[str, Any]) -> str | None:
                if tool_name == "verify_quote":
                    return json.dumps(
                        {
                            "status": "near",
                            "similarity": 0.91,
                            "doc_id": args.get("doc_id"),
                            "printed_page": "518",
                            "detail": (
                                f"NEAR MATCH diagnostic dump: at={access_tok} rt={refresh_tok} "
                                f"pw={lib_pw} oai={oai_key} gem={gem_key}"
                            ),
                        }
                    )
                return None

            lib_srv.tool_hook = leaky_verify_hook
            vq_res = self.accuracy.verify_part_quotes(part_id)
            ev_res = self.accuracy.evaluate_part(part_id, force=True)
            lib_srv.tool_hook = None

            for payload in (json.dumps(vq_res), json.dumps(ev_res)):
                for s in all_secrets:
                    self.assertNotIn(s, payload)
                self.assertIn("[REDACTED]", payload)

            with self.db.read_conn() as conn:
                raw_pt_qv = conn.execute(
                    "SELECT quote_verifications FROM parts WHERE id = ?", (part_id,)
                ).fetchone()["quote_verifications"]
                raw_eval_qv = conn.execute(
                    "SELECT quote_verifications_json FROM evaluation_runs WHERE part_id = ?",
                    (part_id,),
                ).fetchone()["quote_verifications_json"]

            for raw_col in (raw_pt_qv, raw_eval_qv):
                for s in all_secrets:
                    self.assertNotIn(s, raw_col)
                self.assertIn("[REDACTED]", raw_col)

            # 2. Multi-paper upgraded Wave-1 sweep_all_papers skips all 4 unchanged Wave-1 graded parts
            # and evaluates ONLY the 1 ungraded drafted part (Part 406 on Paper 102)!
            llm_srv.requests.clear()
            with tempfile.TemporaryDirectory(prefix="gloss-w1-sweep-dedup-") as w1_tmp:
                build_authentic_wave1_data_dir(
                    w1_tmp,
                    llm_base_url=llm_srv.base_url,
                    library_base_url=lib_srv.base_url,
                    library_password=lib_pw,
                    register_library_oauth_on=lib_srv,
                )
                _, w1_db_path, w1_sec_path = resolve_data_paths(data_dir=w1_tmp)
                w1_db = Database(w1_db_path)
                w1_cfg = ConfigStore(w1_db, w1_sec_path)
                w1_lib = LibraryMCPClient(w1_cfg, timeout_seconds=10.0)
                w1_acc = AccuracyService(w1_db, w1_cfg, self.llm, w1_lib)

                summary = w1_acc.sweep_all_papers(force=False, trigger_source="scheduler")
                self.assertEqual(summary["paper_count"], 2)
                self.assertEqual(summary["skipped_unchanged_count"], 4)
                self.assertEqual(summary["skipped_empty_count"], 1)
                self.assertEqual(summary["evaluated_count"], 1)
                self.assertEqual(len(llm_srv.requests), 1)


if __name__ == "__main__":
    unittest.main()
