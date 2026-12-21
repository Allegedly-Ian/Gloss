"""End-to-end HTTP release smoke suite and audit regression checks for Gloss."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from tests.helpers import MockLLMServer, MockLibraryServer, RunningGlossServer

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "gloss" / "static"


class ReleaseSmokeTests(unittest.TestCase):
    """Full scholar journey over real GlossHTTPServer plus surgical-fix regression checks."""

    def test_full_scholar_journey_end_to_end_over_http(self) -> None:
        stream_fail_405 = False
        coach_seq_mode = "partial"

        def llm_responder(provider: str, model: str, headers: dict[str, str], body: dict[str, Any]) -> Any:
            if provider == "gemini":
                # Fast real-time coach slot (streaming + JSON fallback).
                with llm.lock:
                    is_stream_call = bool(
                        stream_fail_405 and llm.requests and llm.requests[-1]["stream"]
                    )
                if is_stream_call:
                    return (405, json.dumps({"error": "upstream streaming disabled"}))
                if coach_seq_mode == "satisfied":
                    return json.dumps(
                        {
                            "job_state": "satisfied",
                            "fulfilled": ["Quoted Leibniz Equivalence verbatim and tied it to substantivalism."],
                            "what_else_to_write": [],
                            "sentence_note": "2 of 3 target sentences used.",
                        }
                    )
                return json.dumps(
                    {
                        "job_state": "partial",
                        "fulfilled": ["Stated Earman and Norton's Leibniz Equivalence principle."],
                        "what_else_to_write": ["Connect the principle to hole diffeomorphisms."],
                        "sentence_note": "2 of 3 target sentences used.",
                    }
                )

            # Frontier accuracy slot (`openai` / `gpt-4.1`): assign Red/Yellow/Green deterministically.
            prompt_text = json.dumps(body)
            if "clocks stop ticking" in prompt_text:
                return json.dumps(
                    {
                        "status": "red",
                        "summary": "Direct quotation is fabricated and absent from attached sources.",
                        "rationale": "Neither Earman & Norton (1987) nor Maudlin (1988) contains this quote.",
                        "citations": [{"source": "Earman & Norton (1987)", "locator": "p. 518"}],
                    }
                )
            if "exact same physical situation" in prompt_text:
                return json.dumps(
                    {
                        "status": "yellow",
                        "summary": "Quotation is slightly altered from printed p. 518.",
                        "rationale": "Primary text reads 'the same physical situation' without 'exact'.",
                        "citations": [{"source": "Earman & Norton (1987)", "locator": "p. 518"}],
                    }
                )
            return json.dumps(
                {
                    "status": "green",
                    "summary": "Accurate formulation grounded in attached primary sources.",
                    "rationale": "Matches Earman & Norton (1987, p. 518) verbatim.",
                    "citations": [{"source": "Earman & Norton (1987)", "locator": "p. 518"}],
                }
            )

        with (
            tempfile.TemporaryDirectory(prefix="gloss-release-smoke-") as td,
            MockLibraryServer(password="release-lib-secret-42") as lib,
            MockLLMServer(responder=llm_responder) as llm,
        ):
            nested_data_dir = Path(td) / "gloss_data"
            with RunningGlossServer(
                enable_scheduler=True,
                seed_if_empty=True,
                data_dir=nested_data_dir,
            ) as srv:
                # 1. First-boot health, static assets, templates, seeded paper & 0700/0600 permissions
                st, health = srv.request_json("GET", "/api/health")
                self.assertEqual(st, 200)
                self.assertEqual(health["status"], "ok")

                for static_path in ("/", "/static/js/app.js", "/static/css/app.css"):
                    st_s, _, raw_s = srv.request("GET", static_path)
                    self.assertEqual(st_s, 200, f"Expected 200 for {static_path}")
                    self.assertTrue(raw_s)

                st_tpl, tpl_data = srv.request_json("GET", "/api/templates")
                self.assertEqual(st_tpl, 200)
                self.assertEqual(len(tpl_data["templates"]), 3)

                st_list, papers_data = srv.request_json("GET", "/api/papers")
                self.assertEqual(st_list, 200)
                self.assertEqual(len(papers_data["papers"]), 1)
                paper_id = papers_data["papers"][0]["id"]

                st_tree, tree = srv.request_json("GET", f"/api/papers/{paper_id}")
                self.assertEqual(st_tree, 200)
                self.assertIn("Hole Argument", tree["title"])
                self.assertGreaterEqual(len(tree["sections"]), 1)
                sec0 = tree["sections"][0]
                para0 = sec0["paragraphs"][0]
                para1 = sec0["paragraphs"][1]
                pt_green_id = para0["parts"][0]["id"]
                pt_yellow_id = para0["parts"][1]["id"]
                empty_part_id = para1["parts"][0]["id"]
                self.assertEqual(para1["parts"][0]["draft_text"], "")

                self.assertEqual(stat.S_IMODE(os.stat(nested_data_dir).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.stat(nested_data_dir / "gloss.db").st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(nested_data_dir / "secrets.json").st_mode), 0o600)

                # 2. Settings (masked secrets) + OAuth 2.1 PKCE login + MCP session preservation
                st_set, set_res = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {
                        "frontier": {
                            "provider": "openai",
                            "model": "gpt-4.1",
                            "base_url": llm.base_url,
                        },
                        "fast": {
                            "provider": "gemini",
                            "model": "gemini-2.5-flash",
                            "base_url": llm.base_url,
                        },
                        "api_keys": {
                            "openai": "mock-oai-cred-frontier-9999",
                            "gemini": "gem-fast-secret-8888",
                        },
                        "library_url": f"{lib.base_url}/mcp/",
                        "library_password": "release-lib-secret-42",
                        "scheduler_enabled": False,
                        "scheduler_interval_seconds": 3600,
                    },
                )
                self.assertEqual(st_set, 200)
                self.assertEqual(set_res["library_url"], lib.base_url)
                self.assertTrue(set_res["library_has_password"])
                set_blob = json.dumps(set_res)
                for secret in ("mock-oai-cred-frontier-9999", "gem-fast-secret-8888", "release-lib-secret-42"):
                    self.assertNotIn(secret, set_blob)

                st_conn, conn_res = srv.request_json("POST", "/api/library/connect", {})
                self.assertEqual(st_conn, 200)
                self.assertTrue(conn_res["connected"])
                self.assertEqual(len(lib.register_calls), 1)
                self.assertEqual(len(lib.authorize_calls), 1)
                self.assertEqual(len(lib.login_calls), 1)
                self.assertEqual(len(lib.token_calls), 1)
                init_calls_before = sum(1 for c in lib.mcp_calls if c["rpc"].get("method") == "initialize")
                self.assertEqual(init_calls_before, 1)

                # Unrelated Settings save sending unchanged library_url must NOT tear down live MCP session
                st_set2, set_res2 = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {
                        "library_url": lib.base_url,
                        "example_slot": "frontier",
                    },
                )
                self.assertEqual(st_set2, 200)
                self.assertEqual(set_res2["example_slot"], "frontier")
                st_docs, docs_res = srv.request_json("GET", "/api/library/documents")
                self.assertEqual(st_docs, 200)
                self.assertIn("earman-norton-1987", docs_res["text"])
                st_info, info_res = srv.request_json("GET", "/api/library/documents/earman-norton-1987")
                self.assertEqual(st_info, 200)
                self.assertIn("Hole Story", info_res["text"])
                init_calls_after = sum(1 for c in lib.mcp_calls if c["rpc"].get("method") == "initialize")
                self.assertEqual(init_calls_after, 1)

                # 3. Create, edit, split, merge, and cross-paragraph reparent Parts
                green_draft = (
                    'According to Earman and Norton, "Diffeomorphic models represent the same physical situation." '
                    "Manifold substantivalism must therefore confront hole diffeomorphisms."
                )
                yellow_draft = (
                    'Substantivalists deny that "Diffeomorphic models represent the exact same physical situation." '
                    "That denial invites modal underdetermination."
                )
                red_draft = (
                    'Critics allege that "Spacetime points dissolve whenever clocks stop ticking." '
                    "No primary text supports this reading."
                )

                st_g, pt_g = srv.request_json("PATCH", f"/api/parts/{pt_green_id}", {"draft_text": green_draft})
                self.assertEqual(st_g, 200)
                self.assertEqual(pt_g["sentence_count"], 2)

                st_y, pt_y = srv.request_json("PATCH", f"/api/parts/{pt_yellow_id}", {"draft_text": yellow_draft})
                self.assertEqual(st_y, 200)
                self.assertEqual(pt_y["sentence_count"], 2)

                st_r_new, pt_red = srv.request_json(
                    "POST",
                    f"/api/paragraphs/{para0['id']}/parts",
                    {"job": "Evaluate an unsupported quotation.", "draft_text": red_draft},
                )
                self.assertEqual(st_r_new, 201)
                pt_red_id = pt_red["id"]

                st_sp_new, pt_split = srv.request_json(
                    "POST",
                    f"/api/paragraphs/{para0['id']}/parts",
                    {
                        "job": "State lemma and corollary before splitting.",
                        "draft_text": "Split lemma states diffeomorphism invariance. Split corollary rejects primitive identity.",
                    },
                )
                self.assertEqual(st_sp_new, 201)
                pt_split_id = pt_split["id"]

                st_split, split_res = srv.request_json(
                    "POST",
                    f"/api/parts/{pt_split_id}/split",
                    {"sentence_index": 1},
                )
                self.assertEqual(st_split, 200)
                right_part_id = split_res["right_part"]["id"]
                self.assertEqual(split_res["snapshot_revision"]["reason"], "split")

                # Merge the newly split right Part back into pt_split_id
                st_merge, merge_res = srv.request_json(
                    "POST",
                    f"/api/parts/{right_part_id}/merge",
                    {"direction": "prev"},
                )
                self.assertEqual(st_merge, 200)
                self.assertEqual(merge_res["part"]["id"], pt_split_id)
                self.assertEqual(merge_res["surviving_part_id"], pt_split_id)
                self.assertEqual(merge_res["absorbed_part_id"], right_part_id)
                snap_reasons = {r["reason"] for r in merge_res["snapshot_revisions"]}
                self.assertEqual(snap_reasons, {"merge", "merge_absorbed"})

                # Attach a Part-scoped reading + manual revision to pt_split_id, then reparent into para1
                st_part_rd, part_rd = srv.request_json(
                    "POST",
                    f"/api/papers/{paper_id}/readings",
                    {
                        "scope_type": "part",
                        "scope_id": pt_split_id,
                        "doc_id": "maudlin-1988",
                        "doc_title": "Maudlin (1988)",
                        "kind": "pages",
                        "locator": "p. 86",
                        "content_text": "--- page 5 (printed 86) ---\nMetric essentialism note.",
                        "pull": False,
                    },
                )
                self.assertEqual(st_part_rd, 201)
                st_rev_pre_move, _ = srv.request_json("POST", f"/api/parts/{pt_split_id}/revisions", {"reason": "manual"})
                self.assertEqual(st_rev_pre_move, 201)

                st_move, move_res = srv.request_json(
                    "POST",
                    f"/api/parts/{pt_split_id}/move",
                    {"paragraph_id": para1["id"], "position": 0},
                )
                self.assertEqual(st_move, 200)
                self.assertTrue(move_res["moved_across_paragraphs"])
                self.assertEqual(move_res["id"], pt_split_id)
                self.assertEqual(move_res["paragraph_id"], para1["id"])
                self.assertEqual(move_res["position"], 0)
                self.assertIn("source_paragraph", move_res)
                self.assertIn("target_paragraph", move_res)

                # Verify contiguous positions and preserved revisions + reading on reparented Part
                _, tree_post_move = srv.request_json("GET", f"/api/papers/{paper_id}")
                p0_after = tree_post_move["sections"][0]["paragraphs"][0]["parts"]
                p1_after = tree_post_move["sections"][0]["paragraphs"][1]["parts"]
                self.assertEqual([p["position"] for p in p0_after], list(range(len(p0_after))))
                self.assertEqual([p["position"] for p in p1_after], list(range(len(p1_after))))
                self.assertEqual(p1_after[0]["id"], pt_split_id)
                _, moved_revs = srv.request_json("GET", f"/api/parts/{pt_split_id}/revisions")
                self.assertGreaterEqual(len(moved_revs["revisions"]), 3)
                _, moved_rds = srv.request_json("GET", f"/api/papers/{paper_id}/readings?part_id={pt_split_id}")
                self.assertIn(part_rd["id"], {r["id"] for r in moved_rds["readings"]})

                # 4. Real-time streaming SSE coaching + upstream 405 fallback + direct JSON fallback
                st_sse, hdrs_sse, resp_sse = srv.open_sse(
                    "POST",
                    f"/api/parts/{pt_green_id}/coach/stream",
                    {"draft_text": green_draft, "seq": 1},
                )
                self.assertEqual(st_sse, 200)
                self.assertIn("text/event-stream", hdrs_sse.get("content-type", "").lower())
                try:
                    sse_events = list(srv.iter_sse_events(resp_sse))
                finally:
                    resp_sse.close()
                event_names = [name for name, _ in sse_events]
                self.assertEqual(event_names[0], "meta")
                self.assertIn("delta", event_names)
                self.assertEqual(event_names[-1], "done")
                delta_payloads = [p for n, p in sse_events if n == "delta"]
                self.assertTrue(any("partial" in p for p in delta_payloads))
                done_payload = sse_events[-1][1]
                self.assertFalse(done_payload["stale"])
                self.assertEqual(done_payload["coach_feedback"]["job_state"], "partial")
                self.assertTrue(any(r["provider"] == "gemini" and r["stream"] for r in llm.requests))

                # Upstream 405 on streaming triggers transparent non-streaming fallback inside SSE stream
                stream_fail_405 = True
                st_fb, _, resp_fb = srv.open_sse(
                    "POST",
                    f"/api/parts/{pt_green_id}/coach/stream",
                    {"draft_text": green_draft, "seq": 2},
                )
                self.assertEqual(st_fb, 200)
                try:
                    fb_events = list(srv.iter_sse_events(resp_fb))
                finally:
                    resp_fb.close()
                stream_fail_405 = False
                self.assertEqual(fb_events[-1][0], "done")
                self.assertFalse(fb_events[-1][1]["stale"])
                self.assertTrue(any(r["provider"] == "gemini" and not r["stream"] for r in llm.requests))

                # Direct JSON fallback endpoint with monotonic seq stale check
                coach_seq_mode = "satisfied"
                st_cj, cj_res = srv.request_json(
                    "POST",
                    f"/api/parts/{pt_green_id}/coach",
                    {"draft_text": green_draft, "seq": 3},
                )
                self.assertEqual(st_cj, 200)
                self.assertFalse(cj_res["stale"])
                self.assertEqual(cj_res["coach_feedback"]["job_state"], "satisfied")

                st_stale, stale_res = srv.request_json(
                    "POST",
                    f"/api/parts/{pt_green_id}/coach",
                    {"draft_text": green_draft, "seq": 1},
                )
                self.assertEqual(st_stale, 200)
                self.assertTrue(stale_res["stale"])

                # 5. PDF Library /mcp passage pull, zero-LLM quote verification & auto-suggested readings
                st_pull, pulled_rd = srv.request_json(
                    "POST",
                    f"/api/papers/{paper_id}/readings",
                    {
                        "scope_type": "paper",
                        "scope_id": paper_id,
                        "doc_id": "earman-norton-1987",
                        "doc_title": "Earman & Norton (1987)",
                        "kind": "pages",
                        "query_params": {"start_page": 12, "end_page": 12},
                        "pull": True,
                    },
                )
                self.assertEqual(st_pull, 201)
                self.assertIn("(printed 518)", pulled_rd["content_text"])

                llm_count_before_quotes = len(llm.requests)
                st_vq_g, vq_g = srv.request_json("POST", f"/api/parts/{pt_green_id}/verify-quotes", {})
                st_vq_y, vq_y = srv.request_json("POST", f"/api/parts/{pt_yellow_id}/verify-quotes", {})
                st_vq_r, vq_r = srv.request_json("POST", f"/api/parts/{pt_red_id}/verify-quotes", {})
                self.assertEqual((st_vq_g, st_vq_y, st_vq_r), (200, 200, 200))
                self.assertEqual(vq_g["quote_verifications"][0]["best_match"], "exact")
                self.assertEqual(vq_y["quote_verifications"][0]["best_match"], "near")
                self.assertEqual(vq_r["quote_verifications"][0]["best_match"], "not_found")
                self.assertEqual(len(llm.requests), llm_count_before_quotes)

                st_sugg, sugg_res = srv.request_json("POST", f"/api/parts/{pt_green_id}/suggest-readings", {})
                self.assertEqual(st_sugg, 200)
                self.assertGreaterEqual(len(sugg_res["suggestions"]), 2)
                by_doc = {s["doc_id"]: s for s in sugg_res["suggestions"]}
                self.assertTrue(by_doc["earman-norton-1987"]["already_attached"])
                self.assertIn("maudlin-1988", by_doc)
                attach_payload = dict(by_doc["maudlin-1988"]["attach_payload"])
                attach_payload.update({"scope_type": "part", "scope_id": pt_green_id})
                st_att_sugg, att_sugg = srv.request_json(
                    "POST", f"/api/papers/{paper_id}/readings", attach_payload
                )
                self.assertEqual(st_att_sugg, 201)
                self.assertEqual(att_sugg["doc_id"], "maudlin-1988")

                # 6. accuracy-preview + hourly frontier Red/Yellow/Green sweep + content-hash deduplication
                llm_count_before_preview = len(llm.requests)
                st_prev, prev_res = srv.request_json("GET", f"/api/papers/{paper_id}/accuracy-preview")
                self.assertEqual(st_prev, 200)
                self.assertEqual(len(llm.requests), llm_count_before_preview)
                self.assertEqual(prev_res["dirty_count"], 4)
                self.assertEqual(prev_res["cached_count"], 0)
                self.assertTrue(prev_res["frontier"]["configured"])
                self.assertNotIn("mock-oai-cred-frontier-9999", json.dumps(prev_res))

                # Trigger live background hourly scheduler sweep (1s interval) and wait cleanly
                st_en, _ = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"scheduler_enabled": True, "scheduler_interval_seconds": 1},
                )
                self.assertEqual(st_en, 200)
                deadline = time.monotonic() + 6.0
                sched_st: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    _, sched_st = srv.request_json("GET", "/api/scheduler/status")
                    if sched_st.get("last_run_at") and not sched_st.get("running"):
                        break
                    time.sleep(0.05)
                srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"scheduler_enabled": False, "scheduler_interval_seconds": 3600},
                )
                self.assertTrue(sched_st.get("last_run_at"), f"Scheduler did not finish in time: {sched_st}")

                _, tree_graded = srv.request_json("GET", f"/api/papers/{paper_id}")
                parts_by_id = {
                    pt["id"]: pt
                    for s in tree_graded["sections"]
                    for pa in s["paragraphs"]
                    for pt in pa["parts"]
                }
                self.assertEqual(parts_by_id[pt_green_id]["accuracy_status"], "green")
                self.assertEqual(parts_by_id[pt_split_id]["accuracy_status"], "green")
                self.assertEqual(parts_by_id[pt_yellow_id]["accuracy_status"], "yellow")
                self.assertEqual(parts_by_id[pt_red_id]["accuracy_status"], "red")

                _, eval_hist = srv.request_json("GET", f"/api/parts/{pt_green_id}/evaluations")
                self.assertGreaterEqual(len(eval_hist["evaluations"]), 1)
                self.assertEqual(eval_hist["evaluations"][0]["trigger_source"], "scheduler")

                # Content-hash deduplication: preview shows 0 dirty / 4 cached, non-forced sweep makes 0 LLM calls
                _, prev_cached = srv.request_json("GET", f"/api/papers/{paper_id}/accuracy-preview")
                self.assertEqual(prev_cached["dirty_count"], 0)
                self.assertEqual(prev_cached["cached_count"], 4)
                self.assertEqual(prev_cached["status_counts"]["green"], 2)
                self.assertEqual(prev_cached["status_counts"]["yellow"], 1)
                self.assertEqual(prev_cached["status_counts"]["red"], 1)

                frontier_before_dedup = sum(1 for r in llm.requests if r["provider"] == "openai")
                st_sw2, sw2_res = srv.request_json("POST", f"/api/papers/{paper_id}/accuracy-sweep", {"force": False})
                self.assertEqual(st_sw2, 200)
                self.assertEqual(sw2_res["evaluated_count"], 0)
                self.assertEqual(sw2_res["skipped_unchanged_count"], 4)
                frontier_after_dedup = sum(1 for r in llm.requests if r["provider"] == "openai")
                self.assertEqual(frontier_after_dedup, frontier_before_dedup)

                # Edit graded Part -> modified_since_last_grade flips True and preview detects 1 dirty Part
                edited_green = f"{green_draft} Revised clause for dirty detection."
                st_ed, pt_ed = srv.request_json("PATCH", f"/api/parts/{pt_green_id}", {"draft_text": edited_green})
                self.assertEqual(st_ed, 200)
                self.assertTrue(pt_ed["modified_since_last_grade"])
                _, prev_dirty = srv.request_json("GET", f"/api/papers/{paper_id}/accuracy-preview")
                self.assertEqual(prev_dirty["dirty_count"], 1)
                self.assertEqual(prev_dirty["cached_count"], 3)
                self.assertEqual(prev_dirty["dirty_parts"][0]["part_id"], pt_green_id)
                self.assertEqual(prev_dirty["dirty_parts"][0]["reason"], "modified_since_last_grade")

                # 7. Part revision snapshot (empty vs drafted) & non-destructive restore
                st_empty_rev, empty_rev_res = srv.request_json(
                    "POST", f"/api/parts/{empty_part_id}/revisions", {"reason": "manual"}
                )
                self.assertEqual(st_empty_rev, 201)
                self.assertIsNone(empty_rev_res["revision"])

                st_man_rev, man_rev_res = srv.request_json(
                    "POST", f"/api/parts/{pt_green_id}/revisions", {"reason": "manual"}
                )
                self.assertEqual(st_man_rev, 201)
                self.assertIsNotNone(man_rev_res["revision"])

                _, revs_list = srv.request_json("GET", f"/api/parts/{pt_green_id}/revisions")
                sweep_revs = [r for r in revs_list["revisions"] if r["reason"] == "accuracy_sweep"]
                self.assertTrue(sweep_revs)
                st_rest, rest_res = srv.request_json(
                    "POST",
                    f"/api/parts/{pt_green_id}/revisions/{sweep_revs[0]['id']}/restore",
                    {"restore_job": False},
                )
                self.assertEqual(st_rest, 200)
                self.assertEqual(rest_res["part"]["draft_text"], green_draft)
                _, revs_after_rest = srv.request_json("GET", f"/api/parts/{pt_green_id}/revisions")
                self.assertIn("pre_restore", {r["reason"] for r in revs_after_rest["revisions"]})

                # 8. Paper diagnostics & atomic duplication isolation
                llm_before_diag = len(llm.requests)
                st_diag, diag = srv.request_json("GET", f"/api/papers/{paper_id}/diagnostics")
                self.assertEqual(st_diag, 200)
                self.assertEqual(len(llm.requests), llm_before_diag)
                self.assertEqual(diag["health"], "blocked")
                self.assertFalse(diag["ready_to_export"])
                blockers = diag["accuracy_blockers"]
                self.assertEqual([b["accuracy_status"] for b in blockers], ["red", "yellow"])
                unverified_ids = {u["part_id"] for u in diag["unverified_quote_parts"]}
                self.assertIn(pt_red_id, unverified_ids)

                st_dup, dup_tree = srv.request_json(
                    "POST",
                    f"/api/papers/{paper_id}/duplicate",
                    {"title": "Hole Argument — Smoke Copy"},
                )
                self.assertEqual(st_dup, 201)
                self.assertNotEqual(dup_tree["id"], paper_id)
                self.assertEqual(dup_tree["title"], "Hole Argument — Smoke Copy")
                dup_pt0 = dup_tree["sections"][0]["paragraphs"][0]["parts"][0]
                self.assertEqual(dup_pt0["coach_seq"], 0)
                self.assertEqual(len(dup_tree["readings"]), len(tree_graded["readings"]))
                _, dup_evals = srv.request_json("GET", f"/api/parts/{dup_pt0['id']}/evaluations")
                _, dup_revs = srv.request_json("GET", f"/api/parts/{dup_pt0['id']}/revisions")
                self.assertGreaterEqual(len(dup_evals["evaluations"]), 1)
                self.assertGreaterEqual(len(dup_revs["revisions"]), 2)
                srv.request_json("PATCH", f"/api/parts/{dup_pt0['id']}", {"draft_text": "Isolated copy edit."})
                _, orig_pt0 = srv.request_json("GET", f"/api/parts/{pt_green_id}")
                self.assertEqual(orig_pt0["draft_text"], green_draft)

                # 9. Clean & Annotated Markdown, LaTeX & JSON exports
                st_mc, hdr_mc, raw_mc = srv.request(
                    "GET",
                    f"/api/papers/{paper_id}/export?format=markdown&mode=clean&include_footnotes=1&include_placeholders=0",
                )
                self.assertEqual(st_mc, 200)
                self.assertIn("text/markdown", hdr_mc.get("content-type", ""))
                md_clean = raw_mc.decode("utf-8")
                self.assertIn("Diffeomorphic models represent the same physical situation.", md_clean)
                self.assertIn("[^1]", md_clean)
                self.assertNotIn("[TODO:", md_clean)

                st_ma, _, raw_ma = srv.request(
                    "GET",
                    f"/api/papers/{paper_id}/export?format=markdown&mode=annotated&include_footnotes=1&include_placeholders=1",
                )
                self.assertEqual(st_ma, 200)
                md_annot = raw_ma.decode("utf-8")
                self.assertIn("[TODO:", md_annot)
                self.assertIn("Part 1.1.1", md_annot)
                self.assertIn("[^1]", md_annot)

                st_tc, hdr_tc, raw_tc = srv.request(
                    "GET",
                    f"/api/papers/{paper_id}/export?format=latex&mode=clean&include_footnotes=1&include_placeholders=0",
                )
                self.assertEqual(st_tc, 200)
                self.assertIn("application/x-tex", hdr_tc.get("content-type", ""))
                tex_clean = raw_tc.decode("utf-8")
                self.assertIn(r"\documentclass", tex_clean)
                self.assertIn(r"\begin{document}", tex_clean)
                self.assertIn(r"\footnote{", tex_clean)
                self.assertIn(r"\end{document}", tex_clean)
                self.assertNotIn("[TODO:", tex_clean)

                st_ta, _, raw_ta = srv.request(
                    "GET",
                    f"/api/papers/{paper_id}/export?format=latex&mode=annotated&include_footnotes=1&include_placeholders=1",
                )
                self.assertEqual(st_ta, 200)
                tex_annot = raw_ta.decode("utf-8")
                self.assertIn(r"\documentclass", tex_annot)
                self.assertIn("Part 1.1.1", tex_annot)
                self.assertIn("[TODO:", tex_annot)

                st_js, raw_js_obj = srv.request_json("GET", f"/api/papers/{paper_id}/export?format=json")
                self.assertEqual(st_js, 200)
                self.assertEqual(raw_js_obj["title"], tree["title"])
                self.assertGreaterEqual(len(raw_js_obj["sections"]), 1)

                # Changing Library credentials DOES reset the MCP session and re-initialize
                st_cred, _ = srv.request_json(
                    "PUT",
                    "/api/settings",
                    {"library_bearer_token": "direct-override-token-xyz"},
                )
                self.assertEqual(st_cred, 200)
                st_docs2, _ = srv.request_json("GET", "/api/library/documents")
                self.assertEqual(st_docs2, 200)
                init_calls_final = sum(1 for c in lib.mcp_calls if c["rpc"].get("method") == "initialize")
                self.assertEqual(init_calls_final, 2)

    def test_release_audit_regression_contracts(self) -> None:
        editor_js = (STATIC_DIR / "js" / "editor.js").read_text(encoding="utf-8")
        library_js = (STATIC_DIR / "js" / "library.js").read_text(encoding="utf-8")
        modals_js = (STATIC_DIR / "js" / "modals.js").read_text(encoding="utf-8")
        app_js = (STATIC_DIR / "js" / "app.js").read_text(encoding="utf-8")
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

        # Merge focus & revision labels + empty-draft snapshot guard + paper-switch guards
        self.assertNotIn("res.merged_part", editor_js)
        self.assertIn("res.part?.id ?? res.surviving_part_id", editor_js)
        self.assertIn("res.rebound_revisions_count", editor_js)
        self.assertIn('merge_absorbed: "Before Merge (Absorbed)"', editor_js)
        self.assertIn("if (res?.revision)", editor_js)
        self.assertGreaterEqual(editor_js.count("const ownerPaperId ="), 5)

        # Accessibility & focus management contracts
        self.assertIn('data-lib-tab="attached" role="tab" aria-selected="true"', index_html)
        self.assertIn('data-lib-tab="browse" role="tab" aria-selected="false"', index_html)
        self.assertIn('attachTablistArrowNav(".drawer-tabs", "[data-lib-tab]")', app_js)
        self.assertIn("state.sweepPreviewData = null;", app_js)
        self.assertIn('btn.setAttribute("aria-selected"', library_js)
        self.assertIn('document.getElementById("toggle-library-btn")', library_js)
        self.assertIn('for="set-key-${prov}"', modals_js)
        self.assertIn('for="lib-doc-query"', library_js)
        self.assertIn('for="lib-verify-quote"', library_js)

        # CSS polish: merge_absorbed badge, :focus-visible rings, narrow viewport popover clamp
        self.assertIn(".revision-reason-badge.reason-merge_absorbed", app_css)
        self.assertIn("button:focus-visible", app_css)
        self.assertIn(".sweep-preview-wrap {\n    position: static;", app_css)

        # README accuracy checks
        self.assertIn("`document_info`", readme)
        self.assertNotIn("get_document_info", readme)
        self.assertIn("PDF Library MCP Server (OAuth 2.1 + PKCE)", readme)
        self.assertIn("Save & Test PDF Library Connection", readme)
        self.assertIn("default `3600`, minimum `1`", readme)
        self.assertIn("node --input-type=module --check", readme)


if __name__ == "__main__":
    unittest.main()
