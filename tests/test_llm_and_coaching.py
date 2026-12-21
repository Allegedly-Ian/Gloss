"""Tests for multi-provider LLM wire formats, coaching prompt scoping, stale `seq` races, and examples."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from typing import Any

from gloss.config import ConfigStore, resolve_data_paths
from gloss.db import Database
from gloss.llm import (
    LLMClient,
    LLMConfigError,
    LLMSchemaError,
    LLMUpstreamError,
    extract_json_object,
    validate_accuracy_payload,
    validate_coach_payload,
)
from gloss.services import CoachService, ExampleGeneratorService
from tests.helpers import MockLLMServer


class LLMAndCoachingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gloss-llm-test-")
        _, db_path, secrets_path = resolve_data_paths(data_dir=self._tmp.name)
        self.db = Database(db_path)
        self.config = ConfigStore(self.db, secrets_path)
        self.llm = LLMClient(timeout_seconds=10.0)
        self.coach = CoachService(self.db, self.config, self.llm)
        self.examples = ExampleGeneratorService(self.db, self.config, self.llm)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_gemini_anthropic_and_openai_wire_protocols_and_fenced_json(self) -> None:
        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            # Wrap in ```json ... ``` markdown fence to verify code-fence stripping
            return (
                "Here is the evaluation:\n```json\n"
                + json.dumps(
                    {
                        "status": "GREEN",
                        "summary": f"Verified via {provider}:{model}",
                        "rationale": "Accurate to primary sources.",
                        "citations": ["Earman & Norton 1987, p. 518"],
                    }
                )
                + "\n```"
            )

        with MockLLMServer(responder=responder) as srv:
            # 1. Google Gemini wire protocol
            gem_out = self.llm.generate_json(
                provider="gemini",
                model="gemini-2.5-pro",
                api_key="gem-secret-key-111",
                base_url=srv.base_url,
                system_prompt="SYS_GEM",
                user_prompt="USR_GEM",
            )
            norm_gem = validate_accuracy_payload(gem_out)
            self.assertEqual(norm_gem["status"], "green")
            req_gem = srv.requests[0]
            self.assertEqual(req_gem["path"], "/v1beta/models/gemini-2.5-pro:generateContent")
            self.assertEqual(req_gem["headers"]["x-goog-api-key"], "gem-secret-key-111")
            self.assertEqual(req_gem["body"]["systemInstruction"]["parts"][0]["text"], "SYS_GEM")
            self.assertEqual(
                req_gem["body"]["generationConfig"]["responseMimeType"],
                "application/json",
            )

            # 2. Anthropic wire protocol
            ant_out = self.llm.generate_json(
                provider="anthropic",
                model="claude-sonnet-4-0",
                api_key="ant-secret-key-222",
                base_url=srv.base_url,
                system_prompt="SYS_ANT",
                user_prompt="USR_ANT",
            )
            self.assertEqual(validate_accuracy_payload(ant_out)["summary"], "Verified via anthropic:claude-sonnet-4-0")
            req_ant = srv.requests[1]
            self.assertEqual(req_ant["path"], "/v1/messages")
            self.assertEqual(req_ant["headers"]["x-api-key"], "ant-secret-key-222")
            self.assertEqual(req_ant["headers"]["anthropic-version"], "2023-06-01")
            self.assertEqual(req_ant["body"]["system"], "SYS_ANT")

            # 3. OpenAI-compatible wire protocol
            oai_out = self.llm.generate_json(
                provider="openai",
                model="gpt-4.1-mini",
                api_key="oai-secret-key-333",
                base_url=srv.base_url,
                system_prompt="SYS_OAI",
                user_prompt="USR_OAI",
            )
            self.assertEqual(validate_accuracy_payload(oai_out)["summary"], "Verified via openai:gpt-4.1-mini")
            req_oai = srv.requests[2]
            self.assertEqual(req_oai["path"], "/v1/chat/completions")
            self.assertEqual(req_oai["headers"]["authorization"], "Bearer oai-secret-key-333")
            self.assertEqual(req_oai["body"]["response_format"], {"type": "json_object"})
            self.assertEqual(req_oai["body"]["messages"][0]["role"], "system")

    def test_missing_api_key_schema_validation_and_secret_redaction_on_upstream_error(self) -> None:
        with self.assertRaises(LLMConfigError):
            self.llm.generate_json(
                provider="openai",
                model="gpt-4.1",
                api_key="",
                system_prompt="sys",
                user_prompt="usr",
            )

        with self.assertRaises(LLMSchemaError):
            validate_accuracy_payload({"status": "purple", "summary": "x", "rationale": "y"})

        with self.assertRaises(LLMSchemaError):
            validate_coach_payload({"unexpected": True})

        secret_key = "super-sensitive-api-key-9999"

        def failing_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> tuple[int, str]:
            return 500, json.dumps({"error": f"Rejected key {secret_key} upstream"})

        with MockLLMServer(responder=failing_responder) as srv:
            with self.assertRaises(LLMUpstreamError) as ctx:
                self.llm.generate_json(
                    provider="openai",
                    model="gpt-4.1-mini",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="sys",
                    user_prompt="usr",
                )
            self.assertNotIn(secret_key, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))

    def test_coach_prompt_includes_sibling_part_boundaries_and_syncs_schema_keys(self) -> None:
        paper = self.db.create_paper(
            title="Hole Argument Paper",
            thesis="THESIS_MARKER_XYZ",
            init_structure=False,
        )
        sec = self.db.create_section(paper["id"], "1. Setup", job="SECTION_JOB_MARKER", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="PARAGRAPH_JOB_MARKER", init_children=False)
        pt1 = self.db.create_part(
            para["id"],
            job="TARGET_PART_1_JOB",
            example_text="EXAMPLE_MARKER_1",
            draft_text="Manifold substantivalism posits bare points.",
        )
        self.db.create_part(para["id"], job="SIBLING_PART_2_OUT_OF_SCOPE_JOB")

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            # Return product-spec keys to verify automatic synchronization with llm-providers-spec keys
            return json.dumps(
                {
                    "complete_for_job": False,
                    "fulfilled_points": ["Defined bare points."],
                    "missing_next": ["Explain independence from the metric tensor g."],
                    "scope_note": "Leave hole diffeomorphisms for Part 2.",
                }
            )

        with MockLLMServer(responder=responder) as srv:
            self.config.update_settings(
                {
                    "fast": {
                        "provider": "anthropic",
                        "model": "claude-3-5-haiku-latest",
                        "base_url": srv.base_url,
                    },
                    "api_keys": {"anthropic": "ant-key-coach"},
                }
            )
            res = self.coach.coach_part(
                pt1["id"],
                draft_text="S1. S2. S3. S4.",
                seq=1,
            )
            self.assertFalse(res["stale"])
            fb = res["coach_feedback"]
            self.assertEqual(fb["job_state"], "partial")
            self.assertFalse(fb["complete_for_job"])
            self.assertEqual(fb["what_else_to_write"], ["Explain independence from the metric tensor g."])
            self.assertEqual(fb["missing_next"], fb["what_else_to_write"])
            self.assertEqual(fb["fulfilled"], ["Defined bare points."])
            # Over-budget (>3 sentences) guidance appended automatically
            self.assertIn("4 sentences", fb["sentence_note"])

            sent_prompt = srv.requests[0]["body"]["messages"][0]["content"]
            self.assertIn("THESIS_MARKER_XYZ", sent_prompt)
            self.assertIn("SECTION_JOB_MARKER", sent_prompt)
            self.assertIn("PARAGRAPH_JOB_MARKER", sent_prompt)
            self.assertIn("TARGET_PART_1_JOB", sent_prompt)
            self.assertIn("SIBLING_PART_2_OUT_OF_SCOPE_JOB", sent_prompt)
            self.assertIn("EXAMPLE_MARKER_1", sent_prompt)

    def test_concurrent_out_of_order_coach_seq_discards_stale_response(self) -> None:
        paper = self.db.create_paper("Concurrency Test", init_structure=True)
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

        seq1_entered = threading.Event()
        release_seq1 = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            user_text = body["messages"][1]["content"]
            if "OLD_DRAFT_SEQ_1" in user_text:
                seq1_entered.set()
                release_seq1.wait(timeout=5.0)
                return json.dumps(
                    {
                        "job_state": "partial",
                        "fulfilled": [],
                        "what_else_to_write": ["STALE_ADVICE_FROM_SEQ_1"],
                        "sentence_note": "stale",
                    }
                )
            return json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["All done in seq 2"],
                    "what_else_to_write": [],
                    "sentence_note": "FRESH_NOTE_FROM_SEQ_2",
                }
            )

        with MockLLMServer(responder=responder) as srv:
            self.config.update_settings(
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": srv.base_url},
                    "api_keys": {"openai": "oai-race-key"},
                }
            )

            seq1_result_holder: dict[str, Any] = {}

            def run_seq1() -> None:
                seq1_result_holder["res"] = self.coach.coach_part(
                    part_id,
                    draft_text="OLD_DRAFT_SEQ_1.",
                    seq=1,
                )

            t1 = threading.Thread(target=run_seq1)
            t1.start()
            self.assertTrue(seq1_entered.wait(timeout=5.0))

            # Now seq=2 arrives and finishes BEFORE seq=1 finishes
            res2 = self.coach.coach_part(
                part_id,
                draft_text="NEWER_DRAFT_SEQ_2.",
                seq=2,
            )
            self.assertFalse(res2["stale"])
            self.assertEqual(res2["coach_feedback"]["job_state"], "satisfied")

            # Release seq=1; it must be marked stale and MUST NOT overwrite seq=2 in SQLite!
            release_seq1.set()
            t1.join(timeout=5.0)
            self.assertTrue(seq1_result_holder["res"]["stale"])

            persisted = self.db.get_part(part_id)
            self.assertEqual(persisted["coach_seq"], 2)
            self.assertEqual(persisted["draft_text"], "NEWER_DRAFT_SEQ_2.")
            self.assertEqual(persisted["coach_feedback"]["sentence_note"], "FRESH_NOTE_FROM_SEQ_2")

    def test_example_generation_for_part_section_and_paper(self) -> None:
        paper = self.db.create_paper("Example Generation Paper", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. Intro", job="Intro job", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Para job", init_children=False)
        pt1 = self.db.create_part(para["id"], job="Job 1", example_text="Existing example.")
        pt2 = self.db.create_part(para["id"], job="Job 2", example_text="")

        counter = 0

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            nonlocal counter
            counter += 1
            return json.dumps({"example_text": f"Generated scholarly example #{counter}."})

        with MockLLMServer(responder=responder) as srv:
            self.config.update_settings(
                {
                    "fast": {"provider": "gemini", "model": "gemini-2.5-flash", "base_url": srv.base_url},
                    "api_keys": {"gemini": "gem-ex-key"},
                }
            )

            # Section batch with only_missing=True skips pt1 and generates pt2
            sec_res = self.examples.generate_section_examples(sec["id"], only_missing=True)
            self.assertEqual(sec_res["generated_count"], 1)
            self.assertEqual(sec_res["skipped_count"], 1)
            self.assertEqual(self.db.get_part(pt2["id"])["example_text"], "Generated scholarly example #1.")

            # Regenerating single part overwrites existing example
            updated_pt1 = self.examples.generate_part_example(pt1["id"])
            self.assertEqual(updated_pt1["example_text"], "Generated scholarly example #2.")

    def test_example_slot_frontier_preference_and_generate_paper_examples(self) -> None:
        paper = self.db.create_paper("Paper-Wide Examples", init_structure=False)
        s1 = self.db.create_section(paper["id"], "1. Sec One", job="Sec 1 job", init_children=False)
        s2 = self.db.create_section(paper["id"], "2. Sec Two", job="Sec 2 job", init_children=False)
        p1 = self.db.create_paragraph(s1["id"], job="Para 1", init_children=False)
        p2 = self.db.create_paragraph(s2["id"], job="Para 2", init_children=False)
        pt_existing = self.db.create_part(p1["id"], job="Job A", example_text="Keep this example.")
        pt_missing_1 = self.db.create_part(p1["id"], job="Job B", example_text="")
        pt_missing_2 = self.db.create_part(p2["id"], job="Job C", example_text="")

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            return json.dumps({"example_text": f"Example from {provider}/{model}."})

        with MockLLMServer(responder=responder) as srv:
            self.config.update_settings(
                {
                    "frontier": {
                        "provider": "anthropic",
                        "model": "claude-opus-4-1",
                        "base_url": srv.base_url,
                    },
                    "fast": {
                        "provider": "openai",
                        "model": "gpt-4.1-mini",
                        "base_url": srv.base_url,
                    },
                    "example_slot": "frontier",
                    "api_keys": {
                        "anthropic": "ant-frontier-ex-key",
                        "openai": "oai-fast-ex-key",
                    },
                }
            )

            # Paper-wide batch with only_missing=True fills missing parts across all sections using frontier slot
            batch = self.examples.generate_paper_examples(paper["id"], only_missing=True)
            self.assertEqual(batch["generated_count"], 2)
            self.assertEqual(batch["skipped_count"], 1)
            self.assertEqual(self.db.get_part(pt_existing["id"])["example_text"], "Keep this example.")
            self.assertEqual(
                self.db.get_part(pt_missing_1["id"])["example_text"],
                "Example from anthropic/claude-opus-4-1.",
            )
            self.assertEqual(
                self.db.get_part(pt_missing_2["id"])["example_text"],
                "Example from anthropic/claude-opus-4-1.",
            )

            # Single-part generation with slot_name=None also honors example_slot="frontier"
            single = self.examples.generate_part_example(pt_existing["id"])
            self.assertEqual(single["example_text"], "Example from anthropic/claude-opus-4-1.")
            self.assertTrue(all(r["provider"] == "anthropic" for r in srv.requests))

    def test_clearing_draft_invalidates_inflight_coach_request(self) -> None:
        paper = self.db.create_paper("Clear Draft Race", init_structure=True)
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

        in_llm = threading.Event()
        release_llm = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> str:
            in_llm.set()
            release_llm.wait(timeout=5.0)
            return json.dumps(
                {
                    "job_state": "partial",
                    "fulfilled": ["Drafted opening."],
                    "what_else_to_write": ["Should never appear on cleared draft."],
                    "sentence_note": "stale after clear",
                }
            )

        with MockLLMServer(responder=responder) as srv:
            self.config.update_settings(
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": srv.base_url},
                    "api_keys": {"openai": "oai-clear-race-key"},
                }
            )

            holder: dict[str, Any] = {}

            def run_coach() -> None:
                holder["res"] = self.coach.coach_part(
                    part_id,
                    draft_text="Non-empty sentence being coached.",
                    seq=1,
                )

            t = threading.Thread(target=run_coach)
            t.start()
            self.assertTrue(in_llm.wait(timeout=5.0))

            # Clear draft while coach LLM call is still in flight
            cleared = self.db.update_part(part_id, draft_text="")
            self.assertEqual(cleared["draft_text"], "")
            self.assertIsNone(cleared["coach_feedback"])
            self.assertGreater(cleared["coach_seq"], 1)

            release_llm.set()
            t.join(timeout=5.0)

            self.assertTrue(holder["res"]["stale"])
            persisted = self.db.get_part(part_id)
            self.assertEqual(persisted["draft_text"], "")
            self.assertIsNone(persisted["coach_feedback"])
            self.assertEqual(persisted["accuracy_status"], "ungraded")

    def test_extract_json_object_preserves_outer_json_containing_fenced_code_snippet(self) -> None:
        outer_payload = {
            "status": "yellow",
            "summary": "Qualification needed.",
            "rationale": 'Compare schema snippet:\n```json\n{"inner_example": true}\n```\nwith p. 518.',
            "citations": [],
        }
        parsed = extract_json_object(json.dumps(outer_payload))
        self.assertEqual(parsed["status"], "yellow")
        self.assertIn("inner_example", parsed["rationale"])
        self.assertNotIn("inner_example", parsed)

    def test_stale_equal_seq_after_draft_clear_is_rejected_without_overwriting_draft(self) -> None:
        paper = self.db.create_paper("Seq Boundary Race", init_structure=True)
        part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]
        self.assertEqual(self.db.get_part(part_id)["coach_seq"], 0)

        # Clearing draft bumps coach_seq from 0 to 1 before an already-dispatched seq=1 arrives
        cleared = self.db.update_part(part_id, draft_text="")
        self.assertEqual(cleared["coach_seq"], 1)
        self.assertEqual(cleared["draft_text"], "")

        with MockLLMServer() as srv:
            self.config.update_settings(
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": srv.base_url},
                    "api_keys": {"openai": "oai-seq-eq-key"},
                }
            )
            stale_res = self.coach.coach_part(
                part_id,
                draft_text="Obsolete seq=1 draft that must not resurrect.",
                seq=1,
            )
            self.assertTrue(stale_res["stale"])
            self.assertEqual(len(srv.requests), 0)

            persisted = self.db.get_part(part_id)
            self.assertEqual(persisted["draft_text"], "")
            self.assertIsNone(persisted["coach_feedback"])
            self.assertEqual(persisted["coach_seq"], 1)

            # Next strictly higher sequence (seq=2) succeeds, while duplicate seq=2 is rejected
            fresh_res = self.coach.coach_part(part_id, draft_text="Fresh seq=2 draft.", seq=2)
            self.assertFalse(fresh_res["stale"])
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(self.db.get_part(part_id)["draft_text"], "Fresh seq=2 draft.")

            dup_res = self.coach.coach_part(part_id, draft_text="Duplicate seq=2 draft.", seq=2)
            self.assertTrue(dup_res["stale"])
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(self.db.get_part(part_id)["draft_text"], "Fresh seq=2 draft.")

    def test_gemini_wire_extraction_ignores_null_text_parts(self) -> None:
        mixed_envelope = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": None},
                            {
                                "text": json.dumps(
                                    {
                                        "status": "green",
                                        "summary": "Clean extraction.",
                                        "rationale": "Null text part was ignored rather than stringified.",
                                        "citations": [],
                                    }
                                )
                            },
                        ]
                    }
                }
            ]
        }
        raw_text = LLMClient._extract_wire_text("gemini", mixed_envelope)
        self.assertFalse(raw_text.startswith("None"))
        parsed = validate_accuracy_payload(extract_json_object(raw_text))
        self.assertEqual(parsed["status"], "green")

        null_only_envelope = {"candidates": [{"content": {"parts": [{"text": None}]}}]}
        empty_text = LLMClient._extract_wire_text("gemini", null_only_envelope)
        self.assertEqual(empty_text, "")
        with self.assertRaises(LLMSchemaError):
            extract_json_object(empty_text)


if __name__ == "__main__":
    unittest.main()
