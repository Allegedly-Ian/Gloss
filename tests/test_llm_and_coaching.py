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
    LLMStreamCancelled,
    LLMUpstreamError,
    extract_json_object,
    extract_partial_coach_fields,
    validate_accuracy_payload,
    validate_coach_payload,
    validate_paragraph_rollup_payload,
)
from gloss.services import CoachService, ExampleGeneratorService
from tests.helpers import MockLLMServer, RunningGlossServer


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

    def test_extract_partial_coach_fields_progressive_json(self) -> None:
        self.assertEqual(extract_partial_coach_fields(""), {})
        self.assertEqual(extract_partial_coach_fields('{"job_state": "par'), {})

        p1 = extract_partial_coach_fields('{"job_state": "partial", "fulfilled": ["Defined M."')
        self.assertEqual(p1["job_state"], "partial")
        self.assertEqual(p1["fulfilled"], ["Defined M."])

        p2 = extract_partial_coach_fields(
            '{"job_state": "partial", "fulfilled": ["Defined M."], '
            '"what_else_to_write": ["Explain \\"Leibniz\\" symmetry.", "Still typing'
        )
        self.assertEqual(p2["what_else_to_write"], ['Explain "Leibniz" symmetry.'])

        p3 = extract_partial_coach_fields(
            '```json\n{"complete_for_job": true, "missing_next": [], "scope_note": "Clean 2 sentences."}\n```'
        )
        self.assertEqual(p3["job_state"], "satisfied")
        self.assertEqual(p3["sentence_note"], "Clean 2 sentences.")

    def test_stream_generate_json_all_three_providers_crlf_multiline_null_parts_and_done(self) -> None:
        payload_dict = {
            "job_state": "partial",
            "fulfilled": ["Defined manifold M."],
            "what_else_to_write": ["Contrast with hole diffeomorphism d."],
            "sentence_note": "1 of 3 target sentences.",
        }
        payload_json = json.dumps(payload_dict)
        c1, c2, c3 = payload_json[:28], payload_json[28:72], payload_json[72:]

        def _multiline_sse_data(obj: dict[str, Any]) -> str:
            pretty_lines = json.dumps(obj, indent=2).splitlines()
            return "\r\n".join(f"data: {ln}" for ln in pretty_lines) + "\r\n\r\n"

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            if provider == "gemini":
                # Exercise CRLF, SSE comment, Gemini thought & null text parts, and multiline data frame
                frame1 = (
                    ": keep-alive\r\n"
                    f'data: {json.dumps({"candidates": [{"content": {"parts": [{"thought": True, "text": "hidden"}, {"text": None}]}}]})}\r\n\r\n'
                )
                frame2 = _multiline_sse_data({"candidates": [{"content": {"parts": [{"text": c1}]}}]})
                frame3 = f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": c2}]}}]})}\r\n\r\n'
                frame4 = f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": c3}]}}]})}\r\n\r\n'
                return {"sse_chunks": [frame1, frame2, frame3, frame4]}

            if provider == "anthropic":
                f_start = f'event: message_start\r\ndata: {json.dumps({"type": "message_start"})}\r\n\r\n'
                f_ping = 'event: ping\r\ndata: {"type": "ping"}\r\n\r\n'
                f_think = (
                    'event: content_block_delta\r\n'
                    f'data: {json.dumps({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "ignore"}})}\r\n\r\n'
                )
                f_d1 = "event: content_block_delta\r\n" + _multiline_sse_data(
                    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": c1}}
                )
                f_d2 = f'event: content_block_delta\r\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": c2}})}\r\n\r\n'
                f_d3 = f'event: content_block_delta\r\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": c3}})}\r\n\r\n'
                f_stop = 'event: message_stop\r\ndata: {"type": "message_stop"}\r\n\r\n'
                return {"sse_chunks": [f_start, f_ping, f_think, f_d1, f_d2, f_d3, f_stop]}

            # OpenAI
            o_role = f'data: {json.dumps({"choices": [{"delta": {"role": "assistant"}}]})}\r\n\r\n'
            o_null = f'data: {json.dumps({"choices": [{"delta": {"content": None}}]})}\r\n\r\n'
            o1 = _multiline_sse_data({"choices": [{"delta": {"content": c1}}]})
            o2 = f'data: {json.dumps({"choices": [{"delta": {"content": c2}}]})}\r\n\r\n'
            o3 = f'data: {json.dumps({"choices": [{"delta": {"content": c3}}]})}\r\n\r\n'
            o_done = "data: [DONE]\r\n\r\n"
            return {"sse_chunks": [o_role, o_null, o1, o2, o3, o_done]}

        with MockLLMServer(responder=responder) as srv:
            # 1. Gemini streaming
            gem_deltas: list[str] = []
            gem_res = self.llm.stream_generate_json(
                provider="gemini",
                model="gemini-2.5-flash",
                api_key="gem-stream-key",
                base_url=srv.base_url,
                system_prompt="SYS",
                user_prompt="USR",
                on_delta=gem_deltas.append,
            )
            self.assertEqual(gem_res, payload_dict)
            self.assertEqual(gem_deltas, [c1, c2, c3])
            self.assertEqual(srv.requests[0]["path"], "/v1beta/models/gemini-2.5-flash:streamGenerateContent")
            self.assertEqual(srv.requests[0]["query_params"].get("alt"), ["sse"])
            self.assertEqual(srv.requests[0]["headers"]["x-goog-api-key"], "gem-stream-key")

            # 2. Anthropic streaming
            ant_deltas: list[str] = []
            ant_res = self.llm.stream_generate_json(
                provider="anthropic",
                model="claude-3-5-haiku-latest",
                api_key="ant-stream-key",
                base_url=srv.base_url,
                system_prompt="SYS",
                user_prompt="USR",
                on_delta=ant_deltas.append,
            )
            self.assertEqual(ant_res, payload_dict)
            self.assertEqual(ant_deltas, [c1, c2, c3])
            self.assertEqual(srv.requests[1]["path"], "/v1/messages")
            self.assertTrue(srv.requests[1]["body"].get("stream"))
            self.assertEqual(srv.requests[1]["headers"]["x-api-key"], "ant-stream-key")

            # 3. OpenAI streaming
            oai_deltas: list[str] = []
            oai_res = self.llm.stream_generate_json(
                provider="openai",
                model="gpt-4.1-mini",
                api_key="oai-stream-key",
                base_url=srv.base_url,
                system_prompt="SYS",
                user_prompt="USR",
                on_delta=oai_deltas.append,
            )
            self.assertEqual(oai_res, payload_dict)
            self.assertEqual(oai_deltas, [c1, c2, c3])
            self.assertEqual(srv.requests[2]["path"], "/v1/chat/completions")
            self.assertTrue(srv.requests[2]["body"].get("stream"))
            self.assertEqual(srv.requests[2]["headers"]["authorization"], "Bearer oai-stream-key")

    def test_stream_generate_json_fallbacks_secret_redaction_and_cancel(self) -> None:
        expected = {
            "job_state": "satisfied",
            "fulfilled": ["Point established."],
            "what_else_to_write": [],
            "sentence_note": "1 of 3 sentences.",
        }
        mode = {"kind": "json_ct", "reject_status": 400}
        secret_key = "mock-oai-cred-stream-8888"

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            if mode["kind"] == "json_ct":
                return {
                    "json_body": {
                        "choices": [{"message": {"role": "assistant", "content": json.dumps(expected)}}]
                    }
                }
            if mode["kind"] == "reject_stream":
                if body.get("stream"):
                    return mode["reject_status"], json.dumps({"error": "streaming unsupported"})
                return json.dumps(expected)
            if mode["kind"] == "reject_gemini_stream":
                if srv.requests[-1]["stream"]:
                    return 404, json.dumps({"error": "streamGenerateContent unsupported"})
                return json.dumps(expected)
            if mode["kind"] == "http_500_secret":
                return 500, json.dumps({"error": f"Bad key {secret_key}"})
            if mode["kind"] == "sse_error_secret":
                return {
                    "sse_chunks": [
                        f'event: error\ndata: {json.dumps({"type": "error", "error": {"message": f"Denied {secret_key}"}})}\n\n'
                    ]
                }
            if mode["kind"] == "cancel_test":
                return {
                    "sse_chunks": [
                        f'data: {json.dumps({"choices": [{"delta": {"content": "{""part1""}"}}]})}\n\n',
                        f'data: {json.dumps({"choices": [{"delta": {"content": "part2"}}]})}\n\n',
                        "data: [DONE]\n\n",
                    ]
                }
            return json.dumps(expected)

        with MockLLMServer(responder=responder) as srv:
            # 1. Upstream returns 200 application/json on streaming request -> clean JSON fallback
            fb_reasons: list[str] = []
            res_ct = self.llm.stream_generate_json(
                provider="openai",
                model="gpt-4.1-mini",
                api_key=secret_key,
                base_url=srv.base_url,
                system_prompt="SYS",
                user_prompt="USR",
                on_fallback=fb_reasons.append,
            )
            self.assertEqual(res_ct, expected)
            self.assertEqual(fb_reasons, ["json_content_type"])

            # 2. Upstream rejects streaming with 400, 404, 405, 501 -> clean JSON fallback to non-streaming
            mode["kind"] = "reject_stream"
            for code in (400, 404, 405, 501):
                mode["reject_status"] = code
                reasons: list[str] = []
                res_fb = self.llm.stream_generate_json(
                    provider="openai",
                    model="gpt-4.1-mini",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="SYS",
                    user_prompt="USR",
                    on_fallback=reasons.append,
                )
                self.assertEqual(res_fb, expected)
                self.assertEqual(reasons, [f"http_{code}"])

            # 2b. Gemini :streamGenerateContent?alt=sse 404 -> falls back cleanly to :generateContent
            mode["kind"] = "reject_gemini_stream"
            gem_reasons: list[str] = []
            res_gem_fb = self.llm.stream_generate_json(
                provider="gemini",
                model="gemini-2.5-flash",
                api_key=secret_key,
                base_url=srv.base_url,
                system_prompt="SYS",
                user_prompt="USR",
                on_fallback=gem_reasons.append,
            )
            self.assertEqual(res_gem_fb, expected)
            self.assertEqual(gem_reasons, ["http_404"])
            self.assertEqual(srv.requests[-2]["path"], "/v1beta/models/gemini-2.5-flash:streamGenerateContent")
            self.assertEqual(srv.requests[-1]["path"], "/v1beta/models/gemini-2.5-flash:generateContent")

            # 3. Upstream HTTP 500 does NOT fallback and redacts secret
            mode["kind"] = "http_500_secret"
            with self.assertRaises(LLMUpstreamError) as err500:
                self.llm.stream_generate_json(
                    provider="openai",
                    model="gpt-4.1-mini",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="SYS",
                    user_prompt="USR",
                )
            self.assertNotIn(secret_key, str(err500.exception))
            self.assertIn("[REDACTED]", str(err500.exception))

            # 4. Upstream SSE error frame redacts secret
            mode["kind"] = "sse_error_secret"
            with self.assertRaises(LLMUpstreamError) as err_sse:
                self.llm.stream_generate_json(
                    provider="anthropic",
                    model="claude-3-5-haiku-latest",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="SYS",
                    user_prompt="USR",
                )
            self.assertNotIn(secret_key, str(err_sse.exception))
            self.assertIn("[REDACTED]", str(err_sse.exception))

            # 5. Mid-stream cancellation raises LLMStreamCancelled and closes socket cleanly
            mode["kind"] = "cancel_test"
            with self.assertRaises(LLMStreamCancelled):
                self.llm.stream_generate_json(
                    provider="openai",
                    model="gpt-4.1-mini",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="SYS",
                    user_prompt="USR",
                    should_cancel=lambda: True,
                )

    def test_stream_coach_part_service_races_and_paragraph_rollup(self) -> None:
        paper = self.db.create_paper("Stream Race Paper", init_structure=False)
        sec = self.db.create_section(paper["id"], "1. Sec", init_children=False)
        para = self.db.create_paragraph(sec["id"], job="Two-part argument.", init_children=False)
        pt1 = self.db.create_part(para["id"], job="Part 1 job")
        pt2 = self.db.create_part(para["id"], job="Part 2 job")

        chunk1_sent = threading.Event()
        release_chunk2 = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            user_text = body["messages"][1]["content"]
            if "SLOW_STREAM_SEQ_1" in user_text:
                def gen() -> Any:
                    yield f'data: {json.dumps({"choices": [{"delta": {"content": "{\"job_state\": \"partial\","}}]})}\n\n'
                    chunk1_sent.set()
                    release_chunk2.wait(timeout=5.0)
                    yield f'data: {json.dumps({"choices": [{"delta": {"content": " \"fulfilled\": [], \"what_else_to_write\": [\"STALE\"], \"sentence_note\": \"stale\"}"}}]})}\n\n'
                    yield "data: [DONE]\n\n"
                return {"sse_chunks": gen()}

            return json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Part 1 done cleanly."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences.",
                }
            )

        with MockLLMServer(responder=responder) as srv:
            self.config.update_settings(
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": srv.base_url},
                    "api_keys": {"openai": "oai-stream-race"},
                }
            )

            seq1_events: list[tuple[str, dict[str, Any]]] = []

            def run_stream_seq1() -> None:
                stream = self.coach.stream_coach_part(
                    pt1["id"],
                    draft_text="SLOW_STREAM_SEQ_1 sentence.",
                    seq=1,
                )
                for ev, data in stream:
                    seq1_events.append((ev, data))

            t1 = threading.Thread(target=run_stream_seq1)
            t1.start()
            self.assertTrue(chunk1_sent.wait(timeout=5.0))

            # Newer seq=2 arrives and completes via non-streaming coach_part while seq=1 is mid-stream
            res2 = self.coach.coach_part(pt1["id"], draft_text="FRESH_SEQ_2 sentence.", seq=2)
            self.assertFalse(res2["stale"])
            self.assertEqual(res2["paragraph_rollup"]["satisfied_parts"], 1)
            self.assertEqual(res2["paragraph_rollup"]["total_parts"], 2)
            self.assertEqual(res2["paragraph_rollup"]["status"], "partial")

            # Release seq=1; it must abort cleanly as stale without overwriting seq=2!
            release_chunk2.set()
            t1.join(timeout=5.0)
            self.assertTrue(seq1_events)
            self.assertEqual(seq1_events[-1][0], "done")
            self.assertTrue(seq1_events[-1][1]["stale"])

            persisted = self.db.get_part(pt1["id"])
            self.assertEqual(persisted["coach_seq"], 2)
            self.assertEqual(persisted["draft_text"], "FRESH_SEQ_2 sentence.")
            self.assertEqual(persisted["coach_feedback"]["job_state"], "satisfied")

            # Stream-coaching pt2 to satisfied completes paragraph rollup (100%)
            pt2_events = list(
                self.coach.stream_coach_part(pt2["id"], draft_text="Part 2 complete.", seq=1)
            )
            self.assertEqual(pt2_events[0][0], "meta")
            self.assertTrue(any(ev == "delta" for ev, _ in pt2_events))
            self.assertEqual(pt2_events[-1][0], "done")
            done_data = pt2_events[-1][1]
            self.assertFalse(done_data["stale"])
            self.assertEqual(done_data["paragraph_rollup"]["status"], "satisfied")
            self.assertEqual(done_data["paragraph_rollup"]["completion_pct"], 100)

            # Clearing draft mid-stream invalidates in-flight stream without resurrecting feedback
            chunk1_sent.clear()
            release_chunk2.clear()
            clear_events: list[tuple[str, dict[str, Any]]] = []

            def run_stream_then_clear() -> None:
                for ev, data in self.coach.stream_coach_part(
                    pt1["id"],
                    draft_text="SLOW_STREAM_SEQ_1 about to be cleared.",
                    seq=3,
                ):
                    clear_events.append((ev, data))

            t_clr = threading.Thread(target=run_stream_then_clear)
            t_clr.start()
            self.assertTrue(chunk1_sent.wait(timeout=5.0))
            cleared = self.db.update_part(pt1["id"], draft_text="")
            self.assertEqual(cleared["draft_text"], "")
            self.assertIsNone(cleared["coach_feedback"])
            release_chunk2.set()
            t_clr.join(timeout=5.0)
            self.assertEqual(clear_events[-1][0], "done")
            self.assertTrue(clear_events[-1][1]["stale"])
            after_clr = self.db.get_part(pt1["id"])
            self.assertEqual(after_clr["draft_text"], "")
            self.assertIsNone(after_clr["coach_feedback"])

    def test_http_coach_stream_endpoint_framing_validation_fallback_and_client_disconnect(self) -> None:
        gate_release = threading.Event()
        gate_mode = {"enabled": False, "error_secret": False, "reject_404": False}
        secret_key = "mock-oai-cred-http-sse-7777"

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            if gate_mode["error_secret"]:
                return 500, json.dumps({"error": f"Upstream failed with {secret_key}"})
            if gate_mode["reject_404"]:
                if body.get("stream") or provider == "gemini":
                    if body.get("stream"):
                        return 404, json.dumps({"error": "stream endpoint disabled"})
                return json.dumps(
                    {
                        "job_state": "satisfied",
                        "fulfilled": ["Fallback worked."],
                        "what_else_to_write": [],
                        "sentence_note": "1 of 3 sentences.",
                    }
                )
            if gate_mode["enabled"]:
                def gated_chunks() -> Any:
                    p1 = '{"job_state": "partial", "fulfilled": ["Stated M."], '
                    p2 = '"what_else_to_write": ["Add diffeomorphism d."], "sentence_note": "1 of 3."}'
                    if provider == "gemini":
                        yield f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": p1}]}}]})}\n\n'
                        gate_release.wait(timeout=5.0)
                        yield f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": p2}]}}]})}\n\n'
                    elif provider == "anthropic":
                        yield f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": p1}})}\n\n'
                        gate_release.wait(timeout=5.0)
                        yield f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": p2}})}\n\n'
                        yield 'event: message_stop\ndata: {"type": "message_stop"}\n\n'
                    else:
                        yield f'data: {json.dumps({"choices": [{"delta": {"content": p1}}]})}\n\n'
                        gate_release.wait(timeout=5.0)
                        yield f'data: {json.dumps({"choices": [{"delta": {"content": p2}}]})}\n\n'
                        yield "data: [DONE]\n\n"
                return {"sse_chunks": gated_chunks()}

            return json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Done via stream."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences.",
                }
            )

        with (
            MockLLMServer(responder=responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            # 1. Pre-header JSON 404 for missing part
            st_404, hdrs_404, raw_404 = srv.open_sse("POST", "/api/parts/999999/coach/stream", {"draft_text": "Hi."})
            self.assertEqual(st_404, 404)
            self.assertIn("application/json", hdrs_404.get("content-type", ""))
            self.assertEqual(json.loads(raw_404.decode("utf-8"))["code"], "not_found")

            # 2. Pre-header JSON 400 for missing fast API key
            st_400, hdrs_400, raw_400 = srv.open_sse("POST", f"/api/parts/{part_id}/coach/stream", {"draft_text": "Hi."})
            self.assertEqual(st_400, 400)
            self.assertIn("application/json", hdrs_400.get("content-type", ""))
            self.assertEqual(json.loads(raw_400.decode("utf-8"))["code"], "missing_api_key")

            # 3. Wrong method returns 405 JSON
            st_405, hdrs_405, _ = srv.open_sse("GET", f"/api/parts/{part_id}/coach/stream")
            self.assertEqual(st_405, 405)
            self.assertIn("application/json", hdrs_405.get("content-type", ""))

            # 4. True incremental streaming over HTTP/1.0 without Content-Length across all 3 providers
            for seq_num, (prov, model) in enumerate(
                [
                    ("gemini", "gemini-2.5-flash"),
                    ("anthropic", "claude-3-5-haiku-latest"),
                    ("openai", "gpt-4.1-mini"),
                ],
                start=1,
            ):
                srv.request_json(
                    "PUT",
                    "/api/settings",
                    {
                        "fast": {"provider": prov, "model": model, "base_url": llm_srv.base_url},
                        "api_keys": {prov: secret_key},
                    },
                )
                gate_mode["enabled"] = True
                gate_release.clear()

                st, hdrs, resp = srv.open_sse(
                    "POST",
                    f"/api/parts/{part_id}/coach/stream",
                    {"draft_text": f"Streaming test sentence for {prov}.", "seq": seq_num},
                )
                try:
                    self.assertEqual(st, 200)
                    self.assertIn("text/event-stream", hdrs.get("content-type", ""))
                    self.assertNotIn("content-length", hdrs)
                    self.assertIn("no-cache", hdrs.get("cache-control", ""))
                    self.assertEqual(hdrs.get("x-accel-buffering"), "no")

                    it = srv.iter_sse_events(resp)
                    # Receive meta and FIRST delta WHILE upstream is STILL blocked on gate_release!
                    ev_meta, data_meta = next(it)
                    self.assertEqual(ev_meta, "meta")
                    self.assertEqual(data_meta["provider"], prov)
                    self.assertEqual(data_meta["seq"], seq_num)

                    ev_d1, data_d1 = next(it)
                    self.assertEqual(ev_d1, "delta")
                    self.assertFalse(gate_release.is_set())
                    self.assertEqual(data_d1["partial"].get("job_state"), "partial")

                    # Now release upstream chunk 2 and consume remaining frames through done
                    gate_release.set()
                    rest = list(it)
                    self.assertTrue(any(ev == "delta" for ev, _ in rest))
                    self.assertEqual(rest[-1][0], "done")
                    done_payload = rest[-1][1]
                    self.assertFalse(done_payload["stale"])
                    self.assertEqual(done_payload["coach_feedback"]["job_state"], "partial")
                    self.assertIn("paragraph_rollup", done_payload)
                    self.assertEqual(done_payload["paragraph_rollup"]["partial_parts"], 1)
                finally:
                    resp.close()

            # 5. Client disconnect mid-stream (BrokenPipeError/ConnectionResetError handled cleanly)
            gate_mode["enabled"] = True
            gate_release.clear()
            st_dc, _, resp_dc = srv.open_sse(
                "POST",
                f"/api/parts/{part_id}/coach/stream",
                {"draft_text": "Disconnect mid-stream test.", "seq": 10},
            )
            self.assertEqual(st_dc, 200)
            it_dc = srv.iter_sse_events(resp_dc)
            self.assertEqual(next(it_dc)[0], "meta")
            self.assertEqual(next(it_dc)[0], "delta")
            resp_dc.close()  # Drop client TCP socket mid-stream!
            gate_release.set()

            # 6. Upstream 404 streaming rejection falls back cleanly and delivers done frame
            gate_mode["enabled"] = False
            gate_mode["reject_404"] = True
            st_fb, _, resp_fb = srv.open_sse(
                "POST",
                f"/api/parts/{part_id}/coach/stream",
                {"draft_text": "Fallback after 404 test.", "seq": 11},
            )
            try:
                self.assertEqual(st_fb, 200)
                fb_events = list(srv.iter_sse_events(resp_fb))
                self.assertEqual(fb_events[-1][0], "done")
                self.assertEqual(fb_events[-1][1]["fallback"], "http_404")
                self.assertEqual(fb_events[-1][1]["coach_feedback"]["job_state"], "satisfied")
                self.assertEqual(fb_events[-1][1]["paragraph_rollup"]["satisfied_parts"], 1)
            finally:
                resp_fb.close()

            # 7. Post-header upstream error emits redacted SSE error frame
            gate_mode["reject_404"] = False
            gate_mode["error_secret"] = True
            st_err, _, resp_err = srv.open_sse(
                "POST",
                f"/api/parts/{part_id}/coach/stream",
                {"draft_text": "Error redaction test.", "seq": 12},
            )
            try:
                self.assertEqual(st_err, 200)
                err_events = list(srv.iter_sse_events(resp_err))
                self.assertEqual(err_events[-1][0], "error")
                self.assertNotIn(secret_key, err_events[-1][1]["error"])
                self.assertIn("[REDACTED]", err_events[-1][1]["error"])
            finally:
                resp_err.close()

            # 8. Classic non-streaming POST /api/parts/{id}/coach remains intact with paragraph_rollup
            gate_mode["error_secret"] = False
            classic_st, classic_res = srv.request_json(
                "POST",
                f"/api/parts/{part_id}/coach",
                {"draft_text": "Classic JSON coach intact.", "seq": 13},
            )
            self.assertEqual(classic_st, 200)
            self.assertFalse(classic_res["stale"])
            self.assertIn("paragraph_rollup", classic_res)
            self.assertEqual(classic_res["coach_feedback"]["job_state"], "satisfied")

    def test_stream_text_direct_all_providers_fallback_redaction_and_cancel(self) -> None:
        secret_key = "mock-oai-cred-direct-stream-9999"
        mode = {"kind": "sse", "reject_code": 405}

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            if mode["kind"] == "json_ct":
                return {
                    "json_body": {
                        "candidates": [{"content": {"parts": [{"thought": True, "text": "skip"}, {"text": "JSON fallback text"}]}}]
                    }
                }
            if mode["kind"] == "reject_stream":
                if body.get("stream"):
                    return mode["reject_code"], json.dumps({"error": "stream rejected"})
                return "Non-stream fallback text"
            if mode["kind"] == "bad_sse_json":
                return {"sse_chunks": [f"data: {{not-json {secret_key}}}\n\n"]}
            if mode["kind"] == "cancel_on_ping":
                return {
                    "sse_chunks": [
                        ": heartbeat\n",
                        f'data: {json.dumps({"choices": [{"delta": {"content": "should-not-arrive"}}]})}\n\n',
                        "data: [DONE]\n\n",
                    ]
                }

            if provider == "gemini":
                pretty = json.dumps({"candidates": [{"content": {"parts": [{"text": "GemA"}]}}]}, indent=2).splitlines()
                multi = "\n".join(f"data: {ln}" for ln in pretty) + "\n\n"
                return {
                    "sse_chunks": [
                        f'data: {json.dumps({"candidates": [{"content": {"parts": [{"thought": True, "text": "hidden"}, {"text": None}]}}]})}\n\n',
                        multi,
                        f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": "GemB"}]}}]})}\n\n',
                    ]
                }
            if provider == "anthropic":
                return {
                    "sse_chunks": [
                        'event: message_start\ndata: {"type": "message_start"}\n\n',
                        'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "AntA"}}\n\n',
                        'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "AntB"}}\n\n',
                        'event: message_stop\ndata: {"type": "message_stop"}\n\n',
                    ]
                }
            return {
                "sse_chunks": [
                    'data: {"choices": [{"delta": {"content": "OaiA"}}]}\n\n',
                    'data: {"choices": [{"delta": {"content": "OaiB"}}]}\n\n',
                    "data: [DONE]\n\n",
                ]
            }

        with MockLLMServer(responder=responder) as srv:
            # 1. Direct LLMClient.stream_text across all 3 providers
            gem_chunks = list(
                self.llm.stream_text(
                    provider="gemini",
                    model="gemini-2.5-flash",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="S",
                    user_prompt="U",
                )
            )
            self.assertEqual(gem_chunks, ["GemA", "GemB"])

            ant_chunks = list(
                self.llm.stream_text(
                    provider="anthropic",
                    model="claude-3-5-haiku-latest",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="S",
                    user_prompt="U",
                )
            )
            self.assertEqual(ant_chunks, ["AntA", "AntB"])

            oai_chunks = list(
                self.llm.stream_text(
                    provider="openai",
                    model="gpt-4.1-mini",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="S",
                    user_prompt="U",
                )
            )
            self.assertEqual(oai_chunks, ["OaiA", "OaiB"])

            # 2. application/json fallback on Gemini
            mode["kind"] = "json_ct"
            reasons: list[str] = []
            fb_json = list(
                self.llm.stream_text(
                    provider="gemini",
                    model="gemini-2.5-flash",
                    api_key=secret_key,
                    base_url=srv.base_url,
                    system_prompt="S",
                    user_prompt="U",
                    on_fallback=reasons.append,
                )
            )
            self.assertEqual(fb_json, ["JSON fallback text"])
            self.assertEqual(reasons, ["json_content_type"])

            # 3. 404/405/501 fallback on Anthropic
            mode["kind"] = "reject_stream"
            for code in (404, 405, 501):
                mode["reject_code"] = code
                fb_r: list[str] = []
                fb_txt = list(
                    self.llm.stream_text(
                        provider="anthropic",
                        model="claude-3-5-haiku-latest",
                        api_key=secret_key,
                        base_url=srv.base_url,
                        system_prompt="S",
                        user_prompt="U",
                        on_fallback=fb_r.append,
                    )
                )
                self.assertEqual(fb_txt, ["Non-stream fallback text"])
                self.assertEqual(fb_r, [f"http_{code}"])

            # 4. Malformed SSE JSON error redacts secret
            mode["kind"] = "bad_sse_json"
            with self.assertRaises(LLMUpstreamError) as bad_err:
                list(
                    self.llm.stream_text(
                        provider="openai",
                        model="gpt-4.1-mini",
                        api_key=secret_key,
                        base_url=srv.base_url,
                        system_prompt="S",
                        user_prompt="U",
                    )
                )
            self.assertNotIn(secret_key, str(bad_err.exception))
            self.assertIn("[REDACTED]", str(bad_err.exception))

            # 5. should_cancel aborts immediately on SSE comment heartbeat
            mode["kind"] = "cancel_on_ping"
            with self.assertRaises(LLMStreamCancelled):
                list(
                    self.llm.stream_text(
                        provider="openai",
                        model="gpt-4.1-mini",
                        api_key=secret_key,
                        base_url=srv.base_url,
                        system_prompt="S",
                        user_prompt="U",
                        should_cancel=lambda: True,
                    )
                )

    def test_stream_coach_zero_db_lock_and_stale_sse_events_end_to_end(self) -> None:
        chunk1_sent = threading.Event()
        release_chunk2 = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            user_text = body["messages"][1]["content"]
            if "CONCURRENT_LOCK_CHECK" in user_text or "MIDSTREAM_STALE_TEST" in user_text:
                def gated() -> Any:
                    p1 = '{"job_state": "partial", "fulfilled": ["Opened argument."], '
                    p2 = '"what_else_to_write": ["Finish premise."], "sentence_note": "1 of 3."}'
                    yield f'data: {json.dumps({"choices": [{"delta": {"content": p1}}]})}\n\n'
                    chunk1_sent.set()
                    release_chunk2.wait(timeout=5.0)
                    yield f'data: {json.dumps({"choices": [{"delta": {"content": p2}}]})}\n\n'
                    yield "data: [DONE]\n\n"
                return {"sse_chunks": gated()}
            return json.dumps(
                {
                    "job_state": "satisfied",
                    "fulfilled": ["Fresh seq won."],
                    "what_else_to_write": [],
                    "sentence_note": "1 of 3 sentences.",
                }
            )

        with (
            MockLLMServer(responder=responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "mock-oai-cred-lock-stale"},
                },
            )
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            para = paper["sections"][0]["paragraphs"][0]
            pt0_id = para["parts"][0]["id"]
            pt1_id = para["parts"][1]["id"]

            # 1. Invalid boolean seq rejected pre-header as JSON 400
            bad_st, bad_hdrs, _ = srv.open_sse(
                "POST",
                f"/api/parts/{pt0_id}/coach/stream",
                {"draft_text": "Hi.", "seq": True},
            )
            self.assertEqual(bad_st, 400)
            self.assertIn("application/json", bad_hdrs.get("content-type", ""))

            # 2. Prove ZERO SQLite write lock is held while upstream SSE stream is paused mid-flight
            chunk1_sent.clear()
            release_chunk2.clear()
            st, hdrs, resp = srv.open_sse(
                "POST",
                f"/api/parts/{pt0_id}/coach/stream",
                {"draft_text": "CONCURRENT_LOCK_CHECK sentence.", "seq": 1},
            )
            try:
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("connection", "").lower(), "close")
                self.assertIn("no-cache", hdrs.get("cache-control", ""))
                self.assertIn("no-store", hdrs.get("cache-control", ""))
                self.assertEqual(hdrs.get("x-accel-buffering"), "no")

                it = srv.iter_sse_events(resp)
                ev0, d0 = next(it)
                self.assertEqual(ev0, "meta")
                self.assertEqual(d0.get("phase"), "start")
                ev1, _ = next(it)
                self.assertEqual(ev1, "delta")
                self.assertTrue(chunk1_sent.wait(timeout=5.0))

                # Concurrent SQLite write on sibling Part while SSE stream is open must succeed immediately!
                upd_st, upd_pt = srv.request_json(
                    "PATCH",
                    f"/api/parts/{pt1_id}",
                    {"draft_text": "Concurrent write succeeded while streaming."},
                )
                self.assertEqual(upd_st, 200)
                self.assertEqual(upd_pt["draft_text"], "Concurrent write succeeded while streaming.")

                release_chunk2.set()
                tail = list(it)
                self.assertEqual(tail[-1][0], "done")
                self.assertFalse(tail[-1][1]["stale"])
                self.assertEqual(tail[-1][1]["paragraph_rollup"]["rollup_state"], "partial")
                self.assertIn("coverage_ratio", tail[-1][1]["paragraph_rollup"])
                self.assertIn("remaining_gaps", tail[-1][1]["paragraph_rollup"])
            finally:
                resp.close()

            # 3. Mid-stream stale seq emits explicit `stale` event before terminal `done` (stale=True)
            chunk1_sent.clear()
            release_chunk2.clear()
            st_m, _, resp_m = srv.open_sse(
                "POST",
                f"/api/parts/{pt0_id}/coach/stream",
                {"draft_text": "MIDSTREAM_STALE_TEST old draft.", "seq": 2},
            )
            try:
                self.assertEqual(st_m, 200)
                it_m = srv.iter_sse_events(resp_m)
                self.assertEqual(next(it_m)[0], "meta")
                self.assertEqual(next(it_m)[0], "delta")
                self.assertTrue(chunk1_sent.wait(timeout=5.0))

                # Newer seq=3 arrives via classic coach and wins
                win_st, win_res = srv.request_json(
                    "POST",
                    f"/api/parts/{pt0_id}/coach",
                    {"draft_text": "FRESH_WINNER seq 3.", "seq": 3},
                )
                self.assertEqual(win_st, 200)
                self.assertFalse(win_res["stale"])

                release_chunk2.set()
                rest_m = list(it_m)
                ev_names = [ev for ev, _ in rest_m]
                self.assertIn("stale", ev_names)
                self.assertEqual(rest_m[-1][0], "done")
                self.assertTrue(rest_m[-1][1]["stale"])
            finally:
                resp_m.close()

            # 4. Pre-stream stale seq (seq=1 <= current coach_seq=3) emits `stale` before `done`
            st_pre, _, resp_pre = srv.open_sse(
                "POST",
                f"/api/parts/{pt0_id}/coach/stream",
                {"draft_text": "Very old draft.", "seq": 1},
            )
            try:
                self.assertEqual(st_pre, 200)
                pre_events = list(srv.iter_sse_events(resp_pre))
                self.assertEqual([ev for ev, _ in pre_events], ["meta", "stale", "done"])
                self.assertTrue(pre_events[1][1]["stale"])
                self.assertEqual(pre_events[1][1]["current_seq"], 3)
                self.assertTrue(pre_events[2][1]["stale"])
            finally:
                resp_pre.close()

            # Winner seq=3 remains intact in DB
            _, live_pt = srv.request_json("GET", f"/api/parts/{pt0_id}")
            self.assertEqual(live_pt["coach_seq"], 3)
            self.assertEqual(live_pt["draft_text"], "FRESH_WINNER seq 3.")
            self.assertEqual(live_pt["coach_feedback"]["job_state"], "satisfied")

    def test_paragraph_rollup_service_and_http_get_post_dedup_stale_and_concurrency(self) -> None:
        # 1. Direct schema validator checks
        valid_fb = validate_paragraph_rollup_payload(
            {
                "rollup_state": "in-progress",
                "summary": "Two of three premises drafted.",
                "fulfilled_aspects": ["Premise 1 defined."],
                "remaining_gaps": ["Connect to Leibniz Equivalence."],
                "coherence_note": "Smooth transition between Parts 1 and 2.",
            }
        )
        self.assertEqual(valid_fb["rollup_state"], "partial")
        self.assertEqual(valid_fb["status"], "partial")
        with self.assertRaises(LLMSchemaError):
            validate_paragraph_rollup_payload({"rollup_state": "partial"})  # missing summary
        with self.assertRaises(LLMSchemaError):
            validate_paragraph_rollup_payload({"rollup_state": "bogus", "summary": "x"})

        # 2. Full HTTP GET/POST /api/paragraphs/{id}/rollup lifecycle
        llm_gate_entered = threading.Event()
        llm_gate_release = threading.Event()
        llm_opts = {"gate": False, "call_num": 0}

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            llm_opts["call_num"] += 1
            n = llm_opts["call_num"]
            if llm_opts["gate"]:
                llm_gate_entered.set()
                llm_gate_release.wait(timeout=5.0)
            return json.dumps(
                {
                    "rollup_state": "partial",
                    "summary": f"AI rollup evaluation #{n}: solid opening, needs final link.",
                    "fulfilled_aspects": ["Introduced manifold M."],
                    "remaining_gaps": ["Complete Part 3 inference."],
                    "coherence_note": "Parts stay within sibling scope.",
                }
            )

        with (
            MockLLMServer(responder=responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            para = paper["sections"][0]["paragraphs"][0]
            para_id = para["id"]
            pt0_id = para["parts"][0]["id"]
            pt1_id = para["parts"][1]["id"]

            # 404 on missing paragraph, 405 on unsupported method
            st_404, _ = srv.request_json("GET", "/api/paragraphs/999999/rollup")
            self.assertEqual(st_404, 404)
            st_405, _ = srv.request_json("DELETE", f"/api/paragraphs/{para_id}/rollup")
            self.assertEqual(st_405, 405)

            # GET deterministic rollup (zero LLM calls)
            g_st, g_res = srv.request_json("GET", f"/api/paragraphs/{para_id}/rollup")
            self.assertEqual(g_st, 200)
            self.assertEqual(len(llm_srv.requests), 0)
            self.assertIn("rollup_state", g_res["rollup"])
            self.assertIn("coverage_ratio", g_res["rollup"])
            self.assertIn("remaining_gaps", g_res["rollup"])
            self.assertEqual(g_res["rollup"]["total_parts"], len(para["parts"]))
            self.assertIsNone(g_res["rollup_feedback"])

            # POST without API key: auto mode gracefully returns deterministic rollup; use_ai=True -> 400
            p_auto_st, p_auto = srv.request_json("POST", f"/api/paragraphs/{para_id}/rollup", {})
            self.assertEqual(p_auto_st, 200)
            self.assertEqual(p_auto["source"], "deterministic")
            self.assertTrue(p_auto["warning"])
            self.assertEqual(len(llm_srv.requests), 0)

            p_req_st, p_req = srv.request_json(
                "POST", f"/api/paragraphs/{para_id}/rollup", {"use_ai": True}
            )
            self.assertEqual(p_req_st, 400)
            self.assertEqual(p_req["code"], "missing_api_key")

            # Validation errors -> 400
            bad_mode_st, _ = srv.request_json(
                "POST", f"/api/paragraphs/{para_id}/rollup", {"mode": "invalid"}
            )
            self.assertEqual(bad_mode_st, 400)
            bad_use_ai_st, _ = srv.request_json(
                "POST", f"/api/paragraphs/{para_id}/rollup", {"use_ai": "yes"}
            )
            self.assertEqual(bad_use_ai_st, 400)

            # Configure fast LLM slot and run AI paragraph rollup with gated concurrency check
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "mock-oai-cred-para-rollup"},
                },
            )
            llm_opts["gate"] = True
            llm_gate_entered.clear()
            llm_gate_release.clear()
            holder: dict[str, Any] = {}

            def run_rollup_post() -> None:
                holder["resp"] = srv.request_json("POST", f"/api/paragraphs/{para_id}/rollup", {})

            t_roll = threading.Thread(target=run_rollup_post)
            t_roll.start()
            self.assertTrue(llm_gate_entered.wait(timeout=5.0))

            # Concurrent DB write on unrelated part while LLM rollup is in flight succeeds immediately
            other_pt_id = paper["sections"][1]["paragraphs"][0]["parts"][0]["id"]
            c_st, _ = srv.request_json(
                "PATCH",
                f"/api/parts/{other_pt_id}",
                {"draft_text": "Unblocked write during paragraph rollup."},
            )
            self.assertEqual(c_st, 200)

            llm_gate_release.set()
            t_roll.join(timeout=5.0)
            ai_st, ai_res = holder["resp"]
            self.assertEqual(ai_st, 200)
            self.assertEqual(ai_res["source"], "ai")
            self.assertTrue(ai_res["evaluated"])
            self.assertFalse(ai_res["cached"])
            self.assertFalse(ai_res["rollup_stale"])
            self.assertIsNotNone(ai_res["rollup_checked_at"])
            self.assertIn("evaluation #1", ai_res["rollup_feedback"]["summary"])
            self.assertEqual(len(llm_srv.requests), 1)

            # Persisted rollup appears on GET /api/paragraphs/{id}/rollup AND GET /api/papers/{id}
            _, g_after = srv.request_json("GET", f"/api/paragraphs/{para_id}/rollup")
            self.assertEqual(g_after["rollup_feedback"]["summary"], ai_res["rollup_feedback"]["summary"])
            self.assertFalse(g_after["rollup_stale"])
            _, tree_after = srv.request_json("GET", f"/api/papers/{paper_id}")
            para_in_tree = tree_after["sections"][0]["paragraphs"][0]
            self.assertEqual(para_in_tree["rollup_feedback"]["summary"], ai_res["rollup_feedback"]["summary"])
            self.assertFalse(para_in_tree["rollup_stale"])

            # Hash deduplication: repeated POST with no changes returns cached=True without calling LLM
            llm_opts["gate"] = False
            dedup_st, dedup_res = srv.request_json("POST", f"/api/paragraphs/{para_id}/rollup", {})
            self.assertEqual(dedup_st, 200)
            self.assertTrue(dedup_res["cached"])
            self.assertFalse(dedup_res["evaluated"])
            self.assertEqual(dedup_res["source"], "cache")
            self.assertEqual(len(llm_srv.requests), 1)

            # force=True bypasses cache and refreshes rollup
            frc_st, frc_res = srv.request_json(
                "POST", f"/api/paragraphs/{para_id}/rollup", {"force": True}
            )
            self.assertEqual(frc_st, 200)
            self.assertTrue(frc_res["evaluated"])
            self.assertFalse(frc_res["cached"])
            self.assertEqual(len(llm_srv.requests), 2)
            self.assertIn("evaluation #2", frc_res["rollup_feedback"]["summary"])

            # Editing a Part draft marks paragraph rollup stale, and mid-flight edit preserves stale via pre-call hash
            srv.request_json("PATCH", f"/api/parts/{pt0_id}", {"draft_text": "Edited Part 0 draft."})
            _, g_stale = srv.request_json("GET", f"/api/paragraphs/{para_id}/rollup")
            self.assertTrue(g_stale["rollup_stale"])

            llm_opts["gate"] = True
            llm_gate_entered.clear()
            llm_gate_release.clear()
            holder2: dict[str, Any] = {}

            def run_midflight_rollup() -> None:
                holder2["resp"] = srv.request_json("POST", f"/api/paragraphs/{para_id}/rollup", {})

            t_mid = threading.Thread(target=run_midflight_rollup)
            t_mid.start()
            self.assertTrue(llm_gate_entered.wait(timeout=5.0))
            # Edit Part 1 while rollup #3 is in flight -> saved rollup_hash is pre-edit hash, so rollup_stale stays True!
            srv.request_json("PATCH", f"/api/parts/{pt1_id}", {"draft_text": "Mid-flight edit on Part 1."})
            llm_gate_release.set()
            t_mid.join(timeout=5.0)
            mid_st, mid_res = holder2["resp"]
            self.assertEqual(mid_st, 200)
            self.assertTrue(mid_res["evaluated"])
            self.assertTrue(mid_res["rollup_stale"])
            self.assertNotEqual(mid_res["rollup_hash"], mid_res["current_rollup_hash"])

    def test_sse_post_header_exception_never_falls_through_and_redacts_all_secrets(self) -> None:
        api_secret = "mock-oai-cred-ultra-9999"
        lib_pw = "super-secret-lib-pw-8888"
        lib_tok = "bearer-secret-lib-tok-7777"

        with RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv:
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini"},
                    "api_keys": {"openai": api_secret},
                    "library_url": "https://library.example.org",
                    "library_password": lib_pw,
                    "library_bearer_token": lib_tok,
                },
            )
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            orig_stream = srv.app.coach.stream_coach_part

            def exploding_stream(pid: int, **kwargs: Any) -> Any:
                def _gen() -> Any:
                    yield ("meta", {"part_id": pid, "seq": 1, "phase": "start"})
                    raise RuntimeError(
                        f"Exploded with {api_secret} and {lib_pw} and {lib_tok}"
                    )

                return _gen()

            srv.app.coach.stream_coach_part = exploding_stream  # type: ignore[assignment]
            try:
                st, hdrs, resp = srv.open_sse(
                    "POST",
                    f"/api/parts/{part_id}/coach/stream",
                    {"draft_text": "Trigger post-header exception.", "seq": 1},
                )
                try:
                    self.assertEqual(st, 200)
                    self.assertIn("text/event-stream", hdrs.get("content-type", ""))
                    raw_body = resp.read().decode("utf-8")
                finally:
                    resp.close()
            finally:
                srv.app.coach.stream_coach_part = orig_stream  # type: ignore[assignment]

            # Must NOT contain a second HTTP status line or raw secrets; must emit redacted SSE error frame.
            self.assertNotIn("HTTP/1.", raw_body)
            self.assertNotIn(api_secret, raw_body)
            self.assertNotIn(lib_pw, raw_body)
            self.assertNotIn(lib_tok, raw_body)
            self.assertIn("event: meta", raw_body)
            self.assertIn("event: error", raw_body)
            self.assertIn("[REDACTED]", raw_body)

            # Verify HTTP JSON error responses also scrub all configured secrets.
            orig_get_part = srv.app.db.get_part

            def exploding_get_part(pid: int) -> Any:
                raise RuntimeError(f"DB leaked {api_secret} / {lib_pw} / {lib_tok}")

            srv.app.db.get_part = exploding_get_part  # type: ignore[assignment]
            try:
                err_st, err_body = srv.request_json("GET", f"/api/parts/{part_id}")
            finally:
                srv.app.db.get_part = orig_get_part  # type: ignore[assignment]
            self.assertEqual(err_st, 500)
            serialized = json.dumps(err_body)
            self.assertNotIn(api_secret, serialized)
            self.assertNotIn(lib_pw, serialized)
            self.assertNotIn(lib_tok, serialized)
            self.assertIn("[REDACTED]", serialized)

    def test_extract_partial_coach_fields_handles_preamble_braces_and_code_fences(self) -> None:
        # 1. Mathematical preamble `{M, g}` before inline streaming coach JSON
        buf_inline = (
            'Considering spacetime model {M, g} and dragged model {M, d*g}:\n'
            '{"job_state": "partial", "fulfilled": ["Defined {M, g}."], '
            '"what_else_to_write": ["State Leibniz Equivalence.", "Still typ'
        )
        res_inline = extract_partial_coach_fields(buf_inline)
        self.assertEqual(res_inline["job_state"], "partial")
        self.assertEqual(res_inline["fulfilled"], ["Defined {M, g}."])
        self.assertEqual(res_inline["what_else_to_write"], ["State Leibniz Equivalence."])

        # 2. Preamble `{M, g}` before an UNCLOSED markdown code fence mid-stream
        buf_unclosed_fence = (
            "For the hole diffeomorphism on {M, g}:\n"
            "```json\n"
            '{"job_state": "partial", "fulfilled": ["Named manifold M"], '
            '"what_else_to_write": ["Add p. 518 citation'
        )
        res_unclosed = extract_partial_coach_fields(buf_unclosed_fence)
        self.assertEqual(res_unclosed["job_state"], "partial")
        self.assertEqual(res_unclosed["fulfilled"], ["Named manifold M"])

        # 3. Preamble `{M, g}` + non-coach JSON `{"M": "g"}` before closed code fence
        buf_closed_fence = (
            'Notation {M, g} and {"M": "manifold"}:\n'
            "```\n{M, d*g}\n```\n"
            "```json\n"
            '{"complete_for_job": true, "missing_next": [], "scope_note": "On 2-sentence budget."}\n'
            "```"
        )
        res_closed = extract_partial_coach_fields(buf_closed_fence)
        self.assertEqual(res_closed["job_state"], "satisfied")
        self.assertEqual(res_closed["sentence_note"], "On 2-sentence budget.")

        # 4. Preamble valid non-coach JSON object without fences followed by coach JSON
        buf_noncoach = (
            'Mapping {"M": "manifold"} -> '
            '{"job_state": "partial", "sentence_note": "Keep to 3 sentences."}'
        )
        res_noncoach = extract_partial_coach_fields(buf_noncoach)
        self.assertEqual(res_noncoach["job_state"], "partial")
        self.assertEqual(res_noncoach["sentence_note"], "Keep to 3 sentences.")

    def test_anthropic_wire_extraction_filters_non_text_blocks(self) -> None:
        envelope = {
            "content": [
                {"type": "thinking", "thinking": "Internal reasoning", "text": "DO_NOT_INCLUDE_THINKING"},
                {"type": "redacted_thinking", "data": "abc", "text": "DO_NOT_INCLUDE_REDACTED"},
                {"type": "tool_use", "id": "tool_1", "name": "lookup", "text": "DO_NOT_INCLUDE_TOOL"},
                {"type": "text", "text": None},
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "status": "green",
                            "summary": "Only text blocks extracted.",
                            "rationale": "Non-text Anthropic blocks were filtered cleanly.",
                            "citations": [],
                        }
                    ),
                },
            ]
        }
        raw_text = LLMClient._extract_wire_text("anthropic", envelope)
        self.assertNotIn("DO_NOT_INCLUDE", raw_text)
        parsed = validate_accuracy_payload(extract_json_object(raw_text))
        self.assertEqual(parsed["status"], "green")

        non_text_only = {
            "content": [
                {"type": "thinking", "thinking": "Only thinking", "text": "ignored"},
            ]
        }
        self.assertEqual(LLMClient._extract_wire_text("anthropic", non_text_only), "")
        with self.assertRaises(LLMSchemaError):
            extract_json_object(LLMClient._extract_wire_text("anthropic", non_text_only))

    def test_sse_coach_midstream_part_deletion_emits_404_not_found_never_500(self) -> None:
        chunk1_sent = threading.Event()
        release_chunk2 = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            def gated() -> Any:
                p1 = '{"job_state": "partial", "fulfilled": ["Started."], '
                p2 = '"what_else_to_write": ["Finish."], "sentence_note": "1 of 3."}'
                yield f'data: {json.dumps({"choices": [{"delta": {"content": p1}}]})}\n\n'
                chunk1_sent.set()
                release_chunk2.wait(timeout=5.0)
                yield f'data: {json.dumps({"choices": [{"delta": {"content": p2}}]})}\n\n'
                yield "data: [DONE]\n\n"
            return {"sse_chunks": gated()}

        with (
            MockLLMServer(responder=responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "mock-oai-cred-midstream-del"},
                },
            )
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            st, hdrs, resp = srv.open_sse(
                "POST",
                f"/api/parts/{part_id}/coach/stream",
                {"draft_text": "Sentence about to be deleted mid-stream.", "seq": 1},
            )
            try:
                self.assertEqual(st, 200)
                self.assertIn("text/event-stream", hdrs.get("content-type", ""))
                it = srv.iter_sse_events(resp)
                self.assertEqual(next(it)[0], "meta")
                self.assertEqual(next(it)[0], "delta")
                self.assertTrue(chunk1_sent.wait(timeout=5.0))

                # Delete the Part mid-stream while chunk 2 is paused!
                del_st, _ = srv.request_json("DELETE", f"/api/parts/{part_id}")
                self.assertEqual(del_st, 200)

                release_chunk2.set()
                tail = list(it)
            finally:
                resp.close()

            self.assertEqual(len(tail), 1)
            ev_name, ev_payload = tail[0]
            self.assertEqual(ev_name, "error")
            self.assertEqual(ev_payload["status"], 404)
            self.assertEqual(ev_payload["code"], "not_found")
            self.assertEqual(ev_payload["part_id"], part_id)
            self.assertNotIn("mock-oai-cred-midstream-del", json.dumps(ev_payload))

    def test_adversarial_sse_preamble_braces_and_cascade_or_presave_part_deletion(self) -> None:
        mode = {"phase": "preamble_stream"}
        chunk1_sent = threading.Event()
        release_chunk2 = threading.Event()

        def responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            if mode["phase"] == "preamble_stream":
                # Emit mathematical `{M, g}` AND incidental JSON `{"M": "manifold"}` preamble across chunks
                s1 = 'For Lorentzian model {M, g} and mapping {"M": "manifold"}:\n```json\n{"job_state": "partial", '
                s2 = '"fulfilled": ["Defined {M, g}."], "what_else_to_write": ["State Leibniz Equivalence."], '
                s3 = '"sentence_note": "1 of 3 target sentences."}\n```'
                if provider == "gemini":
                    return {
                        "sse_chunks": [
                            f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": s1}]}}]})}\n\n',
                            f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": s2}]}}]})}\n\n',
                            f'data: {json.dumps({"candidates": [{"content": {"parts": [{"text": s3}]}}]})}\n\n',
                        ]
                    }
                if provider == "anthropic":
                    return {
                        "sse_chunks": [
                            f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": s1}})}\n\n',
                            f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": s2}})}\n\n',
                            f'event: content_block_delta\ndata: {json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": s3}})}\n\n',
                            'event: message_stop\ndata: {"type": "message_stop"}\n\n',
                        ]
                    }
                return {
                    "sse_chunks": [
                        f'data: {json.dumps({"choices": [{"delta": {"content": s1}}]})}\n\n',
                        f'data: {json.dumps({"choices": [{"delta": {"content": s2}}]})}\n\n',
                        f'data: {json.dumps({"choices": [{"delta": {"content": s3}}]})}\n\n',
                        "data: [DONE]\n\n",
                    ]
                }

            def gated() -> Any:
                p1 = '{"job_state": "partial", "fulfilled": ["Opened."], '
                p2 = '"what_else_to_write": ["Conclude."], "sentence_note": "1 of 3."}'
                yield f'data: {json.dumps({"choices": [{"delta": {"content": p1}}]})}\n\n'
                chunk1_sent.set()
                release_chunk2.wait(timeout=5.0)
                yield f'data: {json.dumps({"choices": [{"delta": {"content": p2}}]})}\n\n'
                yield "data: [DONE]\n\n"

            return {"sse_chunks": gated()}

        with (
            MockLLMServer(responder=responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            sec0_id = paper["sections"][0]["id"]
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            # 1. End-to-end SSE streaming with `{M, g}` and `{"M": "manifold"}` preamble across all 3 providers
            for seq_num, (prov, mod) in enumerate(
                [
                    ("gemini", "gemini-2.5-flash"),
                    ("anthropic", "claude-3-5-haiku-latest"),
                    ("openai", "gpt-4.1-mini"),
                ],
                start=1,
            ):
                srv.request_json(
                    "PUT",
                    "/api/settings",
                    {
                        "fast": {"provider": prov, "model": mod, "base_url": llm_srv.base_url},
                        "api_keys": {prov: f"mock-{prov}-cred-preamble"},
                    },
                )
                st, _, resp = srv.open_sse(
                    "POST",
                    f"/api/parts/{part_id}/coach/stream",
                    {"draft_text": f"Let {{M, g}} be a Lorentzian manifold ({prov}).", "seq": seq_num},
                )
                try:
                    self.assertEqual(st, 200)
                    events = list(srv.iter_sse_events(resp))
                finally:
                    resp.close()
                deltas = [d for ev, d in events if ev == "delta"]
                self.assertGreaterEqual(len(deltas), 2)
                self.assertEqual(deltas[0]["partial"].get("job_state"), "partial")
                self.assertEqual(deltas[-1]["partial"].get("fulfilled"), ["Defined {M, g}."])
                self.assertEqual(events[-1][0], "done")
                self.assertFalse(events[-1][1]["stale"])
                self.assertEqual(events[-1][1]["coach_feedback"]["job_state"], "partial")

            # 2. Mid-stream CASCADE deletion via `DELETE /api/sections/{sec0_id}` emits 404 not_found (never 500)
            mode["phase"] = "gated"
            chunk1_sent.clear()
            release_chunk2.clear()
            st_cas, _, resp_cas = srv.open_sse(
                "POST",
                f"/api/parts/{part_id}/coach/stream",
                {"draft_text": "Cascade section deletion mid-stream.", "seq": 10},
            )
            try:
                self.assertEqual(st_cas, 200)
                it_cas = srv.iter_sse_events(resp_cas)
                self.assertEqual(next(it_cas)[0], "meta")
                self.assertEqual(next(it_cas)[0], "delta")
                self.assertTrue(chunk1_sent.wait(timeout=5.0))

                del_sec_st, _ = srv.request_json("DELETE", f"/api/sections/{sec0_id}")
                self.assertEqual(del_sec_st, 200)

                release_chunk2.set()
                tail_cas = list(it_cas)
            finally:
                resp_cas.close()

            self.assertEqual(len(tail_cas), 1)
            self.assertEqual(tail_cas[0][0], "error")
            self.assertEqual(tail_cas[0][1]["status"], 404)
            self.assertEqual(tail_cas[0][1]["code"], "not_found")

            # 3. Post-stream / pre-save Part deletion right as `save_coach_result` executes -> 404 not_found
            _, paper_rem = srv.request_json("GET", f"/api/papers/{paper_id}")
            target_pt_id = paper_rem["sections"][0]["paragraphs"][0]["parts"][0]["id"]
            mode["phase"] = "preamble_stream"
            assert srv.app is not None
            orig_save = srv.app.db.save_coach_result

            def delete_then_save(pid: int, *args: Any, **kwargs: Any) -> Any:
                srv.app.db.delete_part(pid)  # type: ignore[union-attr]
                return orig_save(pid, *args, **kwargs)

            srv.app.db.save_coach_result = delete_then_save  # type: ignore[method-assign]
            try:
                st_ps, _, resp_ps = srv.open_sse(
                    "POST",
                    f"/api/parts/{target_pt_id}/coach/stream",
                    {"draft_text": "Deleted right before save_coach_result.", "seq": 1},
                )
                try:
                    self.assertEqual(st_ps, 200)
                    ps_events = list(srv.iter_sse_events(resp_ps))
                finally:
                    resp_ps.close()
            finally:
                srv.app.db.save_coach_result = orig_save  # type: ignore[method-assign]

            self.assertEqual(ps_events[-1][0], "error")
            self.assertEqual(ps_events[-1][1]["status"], 404)
            self.assertEqual(ps_events[-1][1]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
