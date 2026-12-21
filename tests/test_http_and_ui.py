"""End-to-end HTTP route, secret masking, static UI asset, and path-traversal security tests."""

from __future__ import annotations

import json
import re
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from gloss.server import STATIC_DIR
from tests.helpers import (
    MockLibraryServer,
    MockLLMServer,
    RunningGlossServer,
    build_authentic_wave1_data_dir,
)


class HTTPAndUIContractTests(unittest.TestCase):
    def test_static_ui_assets_and_path_traversal_protection(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv:
            status, hdrs, body = srv.request("GET", "/")
            self.assertEqual(status, 200)
            self.assertIn("text/html", hdrs["content-type"])
            html = body.decode("utf-8")
            self.assertIn("Gloss", html)
            self.assertIn("/static/js/app.js", html)

            for asset in (
                "/static/css/app.css",
                "/static/js/app.js",
                "/static/js/editor.js",
                "/static/js/sentences.js",
                "/static/js/library.js",
                "/static/js/manuscript.js",
                "/static/js/modals.js",
            ):
                a_status, _, a_body = srv.request("GET", asset)
                self.assertEqual(a_status, 200, f"Failed serving {asset}")
                self.assertGreater(len(a_body), 100)

            # Path traversal attempts must be denied with 403
            for bad_path in (
                "/static/../../README.md",
                "/static/%2e%2e/%2e%2e/README.md",
                "/static/..%2f..%2f.gitignore",
            ):
                t_status, _, _ = srv.request("GET", bad_path)
                self.assertEqual(t_status, 403)

            # Encoded NUL and ASCII control bytes must be rejected cleanly with 400
            for nul_path in (
                "/static/%00",
                "/static/js/%00app.js",
                "/%00",
                "/static/%1f",
            ):
                n_status, _, _ = srv.request("GET", nul_path)
                self.assertEqual(n_status, 400, f"Expected 400 for {nul_path}, got {n_status}")

    def test_settings_secret_masking_and_non_destructive_updates(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            raw_gem_key = "mock-gem-cred-9876"
            raw_pw = "ultra-secret-lib-pw"
            raw_bearer = "bearer-secret-tok-4321"

            st, updated = srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {"provider": "gemini", "model": "gemini-2.5-pro"},
                    "fast": {"provider": "anthropic", "model": "claude-3-5-haiku-latest"},
                    "api_keys": {"gemini": raw_gem_key, "anthropic": "mock-ant-cred-5555"},
                    "library_url": "https://lib.example.org/mcp/",
                    "library_password": raw_pw,
                    "library_bearer_token": raw_bearer,
                    "scheduler_interval_seconds": 1800,
                },
            )
            self.assertEqual(st, 200)
            serialized = json.dumps(updated)
            self.assertNotIn(raw_gem_key, serialized)
            self.assertNotIn(raw_pw, serialized)
            self.assertNotIn(raw_bearer, serialized)
            self.assertTrue(updated["providers"]["gemini"]["has_key"])
            self.assertTrue(updated["providers"]["gemini"]["masked_key"].endswith("9876"))
            self.assertEqual(updated["library_url"], "https://lib.example.org")
            self.assertTrue(updated["library_has_password"])
            self.assertTrue(updated["library_has_bearer_token"])

            # Updating unrelated setting or echoing masked placeholder preserves existing secrets
            st2, updated2 = srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "scheduler_interval_seconds": 900,
                    "api_keys": {"gemini": updated["providers"]["gemini"]["masked_key"]},
                },
            )
            self.assertEqual(st2, 200)
            self.assertTrue(updated2["providers"]["gemini"]["has_key"])
            self.assertTrue(updated2["providers"]["anthropic"]["has_key"])
            self.assertTrue(updated2["library_has_password"])

            # Explicit empty string clears secret
            st3, updated3 = srv.request_json(
                "PUT",
                "/api/settings",
                {"api_keys": {"gemini": ""}, "library_bearer_token": ""},
            )
            self.assertEqual(st3, 200)
            self.assertFalse(updated3["providers"]["gemini"]["has_key"])
            self.assertFalse(updated3["library_has_bearer_token"])
            self.assertTrue(updated3["library_has_password"])

    def test_end_to_end_http_workflow_outline_library_coach_accuracy_and_exports(self) -> None:
        def llm_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> str:
            if model == "gpt-4.1-mini":
                user_msg = body["messages"][1]["content"]
                if "illustrating how this Part could fulfill its job" in user_msg:
                    return json.dumps({"example_text": "HTTP generated 2-sentence example. Second sentence."})
                return json.dumps(
                    {
                        "job_state": "partial",
                        "fulfilled": ["Stated Leibniz Equivalence."],
                        "what_else_to_write": ["Show why hole diffeomorphisms violate it."],
                        "sentence_note": "1 of 3 sentences written.",
                    }
                )
            return json.dumps(
                {
                    "status": "green",
                    "summary": "Verified against Earman & Norton (1987, p. 518).",
                    "rationale": "Quote verified exact on page 518.",
                    "citations": [{"source": "Earman & Norton 1987", "locator": "p. 518"}],
                }
            )

        with (
            MockLibraryServer(password="http-lib-pw") as lib_srv,
            MockLLMServer(responder=llm_responder) as llm_srv,
            RunningGlossServer(enable_scheduler=True, seed_if_empty=True) as srv,
        ):
            # Health & initial seeded paper
            h_status, health = srv.request_json("GET", "/api/health")
            self.assertEqual(h_status, 200)
            self.assertEqual(health["status"], "ok")

            _, papers_list = srv.request_json("GET", "/api/papers")
            self.assertEqual(len(papers_list["papers"]), 1)

            # Configure both LLM slots and PDF Library
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "mock-oai-cred-http-test"},
                    "library_url": lib_srv.base_url,
                    "library_password": "http-lib-pw",
                    "scheduler_enabled": True,
                    "scheduler_interval_seconds": 3600,
                },
            )

            # Connect to Library & browse documents over HTTP
            c_status, conn_res = srv.request_json("POST", "/api/library/connect", {})
            self.assertEqual(c_status, 200)
            self.assertTrue(conn_res["connected"])

            d_status, docs_res = srv.request_json("GET", "/api/library/documents?query=Earman")
            self.assertEqual(d_status, 200)
            self.assertIn("earman-norton-1987", docs_res["text"])

            # Import a new Markdown outline via HTTP
            imp_status, paper = srv.request_json(
                "POST",
                "/api/papers/import",
                {
                    "format": "markdown",
                    "content": (
                        "# Spacetime Substantivalism\n"
                        "Author: J. Norton\n"
                        "Thesis: Bare manifold points induce physical indeterminism.\n\n"
                        "## 1. The Hole Argument\n"
                        "Job: Present the hole construction.\n\n"
                        "### Paragraph 1: State Leibniz Equivalence\n"
                        "- Articulate Leibniz Equivalence and cite Earman & Norton.\n"
                    ),
                },
            )
            self.assertEqual(imp_status, 201)
            paper_id = paper["id"]
            sec_id = paper["sections"][0]["id"]
            para_id = paper["sections"][0]["paragraphs"][0]["id"]
            part_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            # Add a second part & reorder
            p2_status, part2 = srv.request_json(
                "POST",
                f"/api/paragraphs/{para_id}/parts",
                {"job": "Derive underdetermination inside region H."},
            )
            self.assertEqual(p2_status, 201)
            mv_status, moved = srv.request_json(
                "POST",
                f"/api/parts/{part2['id']}/move",
                {"direction": "up"},
            )
            self.assertEqual(mv_status, 200)
            self.assertEqual(moved["position"], 0)
            srv.request_json("POST", f"/api/parts/{part2['id']}/move", {"direction": "down"})

            # Generate example for part 1
            ex_status, ex_res = srv.request_json("POST", f"/api/parts/{part_id}/generate-example", {})
            self.assertEqual(ex_status, 200)
            self.assertIn("HTTP generated", ex_res["part"]["example_text"])

            # Pull reading from PDF Library & attach to section
            r_status, reading = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "section",
                    "scope_id": sec_id,
                    "kind": "pages",
                    "doc_id": "earman-norton-1987",
                    "doc_title": "Earman & Norton (1987)",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(r_status, 201)

            # Coach part 1 as author drafts a sentence with a direct quote
            draft = (
                'According to Leibniz Equivalence, '
                '"Diffeomorphic models represent the same physical situation."'
            )
            coach_st, coach_res = srv.request_json(
                "POST",
                f"/api/parts/{part_id}/coach",
                {"draft_text": draft, "seq": 1},
            )
            self.assertEqual(coach_st, 200)
            self.assertEqual(coach_res["coach_feedback"]["job_state"], "partial")

            # Run frontier accuracy check via HTTP (verifies quote + grades green)
            acc_st, acc_res = srv.request_json("POST", f"/api/parts/{part_id}/accuracy-check", {})
            self.assertEqual(acc_st, 200)
            self.assertEqual(acc_res["part"]["accuracy_status"], "green")
            self.assertEqual(acc_res["part"]["quote_verifications"][0]["best_match"], "exact")

            # Evaluation audit log endpoint
            ev_st, ev_res = srv.request_json("GET", f"/api/parts/{part_id}/evaluations")
            self.assertEqual(ev_st, 200)
            self.assertEqual(len(ev_res["evaluations"]), 1)

            # Scheduler status & run-now endpoint
            sc_st, sc_res = srv.request_json("GET", "/api/scheduler/status")
            self.assertEqual(sc_st, 200)
            self.assertTrue(sc_res["enabled"])
            rn_st, rn_res = srv.request_json("POST", "/api/scheduler/run-now", {"force": False})
            self.assertEqual(rn_st, 200)
            self.assertIn("summary", rn_res)

            # Export Markdown, LaTeX, and JSON
            md_st, md_hdrs, md_bytes = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=markdown&include_placeholders=1",
            )
            self.assertEqual(md_st, 200)
            self.assertIn("attachment;", md_hdrs["content-disposition"])
            self.assertIn("[TODO: Derive underdetermination inside region H.]", md_bytes.decode("utf-8"))

            tex_st, _, tex_bytes = srv.request("GET", f"/api/papers/{paper_id}/export?format=latex")
            self.assertEqual(tex_st, 200)
            self.assertIn(r"\section{The Hole Argument}", tex_bytes.decode("utf-8"))

            js_st, _, js_bytes = srv.request("GET", f"/api/papers/{paper_id}/export?format=json")
            self.assertEqual(js_st, 200)
            self.assertEqual(json.loads(js_bytes.decode("utf-8"))["format"], "gloss-outline-v1")

    def test_complete_http_crud_library_proxies_batch_examples_and_paper_sweep_routes(self) -> None:
        def llm_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> str:
            if provider == "anthropic":
                user_msg = body["messages"][0]["content"]
                if "illustrating how this Part could fulfill its job" in user_msg:
                    return json.dumps({"example_text": f"Frontier example via {model}."})
                return json.dumps(
                    {
                        "status": "yellow",
                        "summary": "Charitable tension noted.",
                        "rationale": "Check Maudlin p. 86 qualification.",
                        "citations": [{"source": "Maudlin 1988", "locator": "p. 86"}],
                    }
                )
            return json.dumps({"example_text": f"Fast example via {model}."})

        with (
            MockLibraryServer(password="proxy-pw") as lib_srv,
            MockLLMServer(responder=llm_responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv,
        ):
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {
                        "provider": "anthropic",
                        "model": "claude-opus-4-1",
                        "base_url": llm_srv.base_url,
                    },
                    "fast": {
                        "provider": "openai",
                        "model": "gpt-4.1-mini",
                        "base_url": llm_srv.base_url,
                    },
                    "example_slot": "frontier",
                    "api_keys": {
                        "anthropic": "mock-ant-cred-route-test",
                        "openai": "mock-oai-cred-route-test",
                    },
                    "library_url": lib_srv.base_url,
                    "library_password": "proxy-pw",
                },
            )

            # 1. Sample paper route
            smp_st, sample_paper = srv.request_json("POST", "/api/papers/sample")
            self.assertEqual(smp_st, 201)
            self.assertEqual(sample_paper["part_count"], 18)

            # 2. All Library proxy routes: document info, search, concordance, read-pages, verify-quote
            di_st, di_res = srv.request_json("GET", "/api/library/documents/earman-norton-1987")
            self.assertEqual(di_st, 200)
            self.assertIn("What Price Spacetime Substantivalism?", di_res["text"])

            sr_st, sr_res = srv.request_json(
                "POST",
                "/api/library/search",
                {"query": "Leibniz Equivalence", "doc_id": "earman-norton-1987", "folder": "spacetime"},
            )
            self.assertEqual(sr_st, 200)
            self.assertIn("Search hits", sr_res["text"])

            cc_st, cc_res = srv.request_json(
                "POST",
                "/api/library/concordance",
                {"doc_id": "earman-norton-1987", "terms": "diffeomorphic", "context": 1, "pages": "12-13"},
            )
            self.assertEqual(cc_st, 200)
            self.assertIn("Concordance in earman-norton-1987", cc_res["text"])

            rp_st, rp_res = srv.request_json(
                "POST",
                "/api/library/read-pages",
                {"doc_id": "earman-norton-1987", "start_page": 12, "end_page": 13},
            )
            self.assertEqual(rp_st, 200)
            self.assertIn("printed 518", rp_res["text"])
            self.assertIn("printed 524", rp_res["text"])

            vq_st, vq_res = srv.request_json(
                "POST",
                "/api/library/verify-quote",
                {
                    "doc_id": "earman-norton-1987",
                    "quote": "Diffeomorphic models represent the same physical situation.",
                    "page": 12,
                },
            )
            self.assertEqual(vq_st, 200)
            self.assertEqual(vq_res["verification"]["match_type"], "exact")

            # 3. Create paper + full hierarchy CRUD (POST/PATCH/move/DELETE)
            cp_st, created = srv.request_json(
                "POST",
                "/api/papers",
                {"title": "Draft Paper", "thesis": "Initial thesis", "author": "Init Author", "init_structure": False},
            )
            self.assertEqual(cp_st, 201)
            pid = created["id"]

            up_st, patched_paper = srv.request_json(
                "PATCH",
                f"/api/papers/{pid}",
                {"title": "Revised Paper", "thesis": "Revised thesis", "author": "R. Carnap"},
            )
            self.assertEqual(up_st, 200)
            self.assertEqual(patched_paper["title"], "Revised Paper")
            self.assertEqual(patched_paper["author"], "R. Carnap")

            s1_st, sec1 = srv.request_json(
                "POST",
                f"/api/papers/{pid}/sections",
                {"title": "1. Opening", "job": "Open argument", "init_children": False},
            )
            s2_st, sec2 = srv.request_json(
                "POST",
                f"/api/papers/{pid}/sections",
                {"title": "2. Reply", "job": "Reply job", "init_children": False},
            )
            self.assertEqual(s1_st, 201)
            self.assertEqual(s2_st, 201)

            ps_st, patched_sec = srv.request_json(
                "PATCH",
                f"/api/sections/{sec1['id']}",
                {"title": "1. Revised Opening", "job": "Updated section job"},
            )
            self.assertEqual(ps_st, 200)
            self.assertEqual(patched_sec["title"], "1. Revised Opening")

            ms_st, moved_sec = srv.request_json(
                "POST",
                f"/api/sections/{sec2['id']}/move",
                {"direction": "up"},
            )
            self.assertEqual(ms_st, 200)
            self.assertEqual(moved_sec["position"], 0)

            pr1_st, para1 = srv.request_json(
                "POST",
                f"/api/sections/{sec1['id']}/paragraphs",
                {"job": "Para 1 job", "init_children": False},
            )
            pr2_st, para2 = srv.request_json(
                "POST",
                f"/api/sections/{sec1['id']}/paragraphs",
                {"job": "Para 2 job", "init_children": False},
            )
            self.assertEqual(pr1_st, 201)
            self.assertEqual(pr2_st, 201)

            ppr_st, patched_para = srv.request_json(
                "PATCH",
                f"/api/paragraphs/{para1['id']}",
                {"job": "Updated Para 1 job"},
            )
            self.assertEqual(ppr_st, 200)
            self.assertEqual(patched_para["job"], "Updated Para 1 job")

            mpr_st, moved_para = srv.request_json(
                "POST",
                f"/api/paragraphs/{para2['id']}/move",
                {"direction": "up"},
            )
            self.assertEqual(mpr_st, 200)
            self.assertEqual(moved_para["position"], 0)

            pt1_st, part1 = srv.request_json(
                "POST",
                f"/api/paragraphs/{para1['id']}/parts",
                {"job": "Part 1 job", "draft_text": "Initial draft."},
            )
            pt2_st, part2 = srv.request_json(
                "POST",
                f"/api/paragraphs/{para1['id']}/parts",
                {"job": "Part 2 job"},
            )
            pt3_st, part3 = srv.request_json(
                "POST",
                f"/api/paragraphs/{para2['id']}/parts",
                {"job": "Part 3 job"},
            )
            self.assertEqual((pt1_st, pt2_st, pt3_st), (201, 201, 201))

            ppt_st, patched_part = srv.request_json(
                "PATCH",
                f"/api/parts/{part1['id']}",
                {"job": "Updated Part 1 job", "draft_text": "Revised sentence one. Sentence two."},
            )
            self.assertEqual(ppt_st, 200)
            self.assertEqual(patched_part["sentence_count"], 2)

            # 4. Single-part, section, and paper example generation routes respecting example_slot="frontier"
            ex1_st, ex1 = srv.request_json("POST", f"/api/parts/{part1['id']}/generate-example", {})
            self.assertEqual(ex1_st, 200)
            self.assertEqual(ex1["part"]["example_text"], "Frontier example via claude-opus-4-1.")

            exs_st, exs = srv.request_json(
                "POST",
                f"/api/sections/{sec1['id']}/generate-examples",
                {"only_missing": True},
            )
            self.assertEqual(exs_st, 200)
            self.assertEqual(exs["generated_count"], 2)  # part2 and part3 were missing examples
            self.assertEqual(exs["skipped_count"], 1)  # part1 already had example

            # Add a part in sec2 and test paper-wide generate-examples
            _, para_s2 = srv.request_json(
                "POST",
                f"/api/sections/{sec2['id']}/paragraphs",
                {"job": "Sec 2 para", "init_children": True},
            )
            exp_st, exp = srv.request_json(
                "POST",
                f"/api/papers/{pid}/generate-examples",
                {"only_missing": True},
            )
            self.assertEqual(exp_st, 200)
            self.assertEqual(exp["generated_count"], 1)
            self.assertEqual(exp["skipped_count"], 3)

            # 5. Readings attach, PATCH re-bind, cross-paper rejection, refresh, and DELETE
            att_st, reading = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": pid,
                    "kind": "pages",
                    "doc_id": "maudlin-1988",
                    "doc_title": "Maudlin (1988)",
                    "start_page": 5,
                    "end_page": 5,
                    "pull": True,
                },
            )
            self.assertEqual(att_st, 201)
            self.assertIn("[rev=1]", reading["content_text"])

            # Rebind reading to part1
            rb_st, rebound = srv.request_json(
                "PATCH",
                f"/api/readings/{reading['id']}",
                {"scope_type": "part", "scope_id": part1["id"], "doc_title": "Maudlin 1988 (Part 1)"},
            )
            self.assertEqual(rb_st, 200)
            self.assertEqual(rebound["scope_type"], "part")
            self.assertEqual(rebound["scope_id"], part1["id"])

            # Cross-paper re-binding returns 400
            bad_rb_st, _ = srv.request_json(
                "PATCH",
                f"/api/readings/{reading['id']}",
                {"scope_type": "section", "scope_id": sample_paper["sections"][0]["id"]},
            )
            self.assertEqual(bad_rb_st, 400)

            # 6. Paper accuracy-sweep route + refresh reading invalidating hash
            sw1_st, sw1 = srv.request_json(
                "POST",
                f"/api/papers/{pid}/accuracy-sweep",
                {"force": False},
            )
            self.assertEqual(sw1_st, 200)
            self.assertEqual(sw1["evaluated_count"], 1)
            self.assertEqual(sw1["status_counts"]["yellow"], 1)

            # Second sweep skips unchanged
            sw2_st, sw2 = srv.request_json(
                "POST",
                f"/api/papers/{pid}/accuracy-sweep",
                {"force": False},
            )
            self.assertEqual(sw2_st, 200)
            self.assertEqual(sw2["evaluated_count"], 0)
            self.assertEqual(sw2["skipped_unchanged_count"], 1)

            # Refresh reading pulls [rev=2] and marks part1 stale again
            lib_srv.page_revision = 2
            rf_st, refreshed = srv.request_json("POST", f"/api/readings/{reading['id']}/refresh")
            self.assertEqual(rf_st, 200)
            self.assertIn("[rev=2]", refreshed["content_text"])
            _, pt1_after_rf = srv.request_json("GET", f"/api/parts/{part1['id']}")
            self.assertTrue(pt1_after_rf["accuracy_stale"])

            # Delete reading, part, paragraph, section, and paper over HTTP
            del_r_st, _ = srv.request_json("DELETE", f"/api/readings/{reading['id']}")
            self.assertEqual(del_r_st, 200)

            del_pt_st, _ = srv.request_json("DELETE", f"/api/parts/{part2['id']}")
            self.assertEqual(del_pt_st, 200)

            del_pr_st, _ = srv.request_json("DELETE", f"/api/paragraphs/{para2['id']}")
            self.assertEqual(del_pr_st, 200)

            del_sc_st, _ = srv.request_json("DELETE", f"/api/sections/{sec2['id']}")
            self.assertEqual(del_sc_st, 200)

            del_pp_st, _ = srv.request_json("DELETE", f"/api/papers/{pid}")
            self.assertEqual(del_pp_st, 200)
            missing_st, _ = srv.request_json("GET", f"/api/papers/{pid}")
            self.assertEqual(missing_st, 404)

    def test_frontend_es_module_imports_and_realtime_coach_contracts(self) -> None:
        js_dir = STATIC_DIR / "js"
        exports_by_file: dict[str, set[str]] = {}
        for p in js_dir.glob("*.js"):
            txt = p.read_text(encoding="utf-8")
            exps = set(
                re.findall(r"export\s+(?:async\s+)?(?:function|const|class)\s+([A-Za-z0-9_]+)", txt)
            )
            for m in re.finditer(r"export\s*\{([^}]+)\}", txt):
                for item in m.group(1).split(","):
                    exps.add(item.strip().split()[-1])
            exports_by_file[p.name] = exps

        for p in js_dir.glob("*.js"):
            txt = p.read_text(encoding="utf-8")
            for m in re.finditer(r'import\s*\{([^}]+)\}\s*from\s*"\./([^"]+)"', txt):
                names = [n.strip().split()[0] for n in m.group(1).split(",") if n.strip()]
                target = m.group(2)
                self.assertIn(target, exports_by_file, f"{p.name} imports missing {target}")
                for name in names:
                    self.assertIn(
                        name,
                        exports_by_file[target],
                        f"{p.name} imports unexported '{name}' from {target}",
                    )

        editor_js = (js_dir / "editor.js").read_text(encoding="utf-8")
        sentences_js = (js_dir / "sentences.js").read_text(encoding="utf-8")
        api_js = (js_dir / "api.js").read_text(encoding="utf-8")
        app_js = (js_dir / "app.js").read_text(encoding="utf-8")
        library_js = (js_dir / "library.js").read_text(encoding="utf-8")
        manuscript_js = (js_dir / "manuscript.js").read_text(encoding="utf-8")
        state_js = (js_dir / "state.js").read_text(encoding="utf-8")

        self.assertIn("AbortController", editor_js)
        self.assertIn("650", editor_js)
        self.assertIn("dismissedRedCritiques", editor_js)
        self.assertIn("data-example-chevron", editor_js)
        self.assertIn("cancelInFlightCoach", editor_js)
        self.assertIn("mergePartFromServer", editor_js)
        self.assertIn("renderParagraphRollupInner", editor_js)
        self.assertIn("data-paragraph-rollup", editor_js)
        self.assertIn("api.streamCoachPart", editor_js)
        self.assertIn("streamCoachPart:", api_js)
        self.assertIn("getParagraphRollup:", api_js)
        self.assertIn("evaluateParagraphRollup:", api_js)
        self.assertIn('parsedFrame.event === "stale"', api_js)
        self.assertIn("getReader", api_js)
        self.assertIn("api.coachPart", api_js)
        self.assertIn("computeParagraphJobRollup", state_js)
        self.assertIn("rollup_state:", state_js)
        self.assertIn("coverage_ratio,", state_js)
        self.assertIn("remaining_gaps:", state_js)
        self.assertIn("partCoachStream", state_js)
        self.assertIn("slot = null", api_js)
        self.assertIn("body: slot ? { slot } : {}", api_js)
        self.assertIn("const hadBaseline = state.schedulerStatus !== null;", app_js)
        self.assertIn("browseForm", library_js)
        self.assertIn("lib-preview-output-slot", library_js)
        self.assertIn(r"\u2014", sentences_js)

        # Autosave tracking & flush-before-action contracts
        self.assertIn("autosaveInFlight", state_js)
        self.assertIn("export async function flushPendingAutosaves()", state_js)
        self.assertIn("export function hasPendingAutosaves()", state_js)
        self.assertIn("await flushPendingAutosaves();", app_js)
        self.assertIn("!hasPendingAutosaves()", app_js)
        self.assertIn("await flushPendingAutosaves();", manuscript_js)
        self.assertGreaterEqual(editor_js.count("await flushPendingAutosaves();"), 19)

        # Wave-2 Part Split/Merge/Bridge, Raw-Outline Parse+Preview+Apply, Templates, & Annotated/Footnote Export UI contracts
        modals_js = (js_dir / "modals.js").read_text(encoding="utf-8")
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        app_css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
        self.assertIn("listTemplates:", api_js)
        self.assertIn("parseOutline:", api_js)
        self.assertIn("splitPart:", api_js)
        self.assertIn("mergePart:", api_js)
        self.assertIn("insertBridgePart:", api_js)
        self.assertIn("verifyPartQuotes:", api_js)
        self.assertIn("suggestPartReadings:", api_js)
        self.assertIn("include_footnotes=", api_js)
        self.assertIn('data-action="split-part"', editor_js)
        self.assertIn('data-action="merge-part"', editor_js)
        self.assertIn('data-action="insert-bridge"', editor_js)
        self.assertIn("openParseOutlineModal", modals_js)
        self.assertIn("openTemplatePickerModal", modals_js)
        self.assertIn("await flushPendingAutosaves();", modals_js)
        self.assertIn("data-export-mode", index_html)
        self.assertIn("include-footnotes-toggle", index_html)
        self.assertIn("parse-outline-btn", index_html)
        self.assertIn("exportMode", state_js)
        self.assertIn("includeFootnotes", state_js)
        self.assertIn("createFootnoteCollector", manuscript_js)
        self.assertIn("extractDirectQuotes", manuscript_js)
        self.assertIn("Section Readings:", manuscript_js)
        self.assertIn("Scoped Readings:", manuscript_js)

        # Wave-2 Quote Badges, Suggest Readings, Persistent History Drawer, Readiness Filter, & Keyboard/Focus Mode UI contracts
        self.assertIn("openHistory: new Set()", state_js)
        self.assertIn("partEvaluations: new Map()", state_js)
        self.assertIn("partSuggestedReadings: new Map()", state_js)
        self.assertIn("readinessFilter:", state_js)
        self.assertIn("focusMode:", state_js)
        self.assertIn("focusedPartId:", state_js)
        self.assertIn("export function extractDirectQuotes(", state_js)
        self.assertIn("export function getOrderedPartRefs(", state_js)
        self.assertIn("export function matchesReadinessFilter(", state_js)
        self.assertIn("export function computeReadinessCounts(", state_js)

        self.assertIn("quote-inline-badge", editor_js)
        self.assertIn("data-quote-badges", editor_js)
        self.assertIn('data-action="verify-part-quotes"', editor_js)
        self.assertIn('data-action="suggest-part-readings"', editor_js)
        self.assertIn('data-action="attach-suggested-reading"', editor_js)
        self.assertIn("state.openHistory.has(", editor_js)
        self.assertIn("data-history-drawer", editor_js)
        self.assertIn("data-eval-count", editor_js)
        self.assertIn("trigger_source", editor_js)
        self.assertIn("draft_snapshot", editor_js)
        self.assertIn("renderReadinessFilterPanel", editor_js)
        self.assertIn("over_budget", editor_js)
        self.assertIn("data-readiness-jump", editor_js)
        self.assertIn("renderFocusContextHeader", editor_js)
        self.assertIn("applyFocusModeDom", editor_js)
        self.assertIn("data-focus-rollup", editor_js)
        self.assertIn("stepFocusedPart", editor_js)
        self.assertIn("togglePartExample", editor_js)
        self.assertIn("evaluate-paragraph-rollup", editor_js)
        self.assertIn("api.evaluateParagraphRollup", editor_js)
        self.assertIn("payload.split_at = cursorPos", editor_js)
        self.assertGreaterEqual(editor_js.count("await flushPendingAutosaves();"), 23)

        self.assertIn("openLibrarySuggestionsForPart", library_js)
        self.assertIn("openLibraryVerifyQuote", library_js)
        self.assertIn('data-lib-action="attach-suggestion"', library_js)
        self.assertIn('data-lib-action="run-suggest-readings"', library_js)
        self.assertIn("already_attached", library_js)
        self.assertIn("await flushPendingAutosaves();", library_js)

        self.assertIn("toggle-focus-btn", app_js)
        self.assertIn('ev.key === "ArrowUp"', app_js)
        self.assertIn('ev.key === "ArrowDown"', app_js)
        self.assertIn('ev.key === "Enter"', app_js)
        self.assertIn('ev.key.toLowerCase() === "e"', app_js)
        self.assertIn('ev.key.toLowerCase() === "f"', app_js)
        self.assertIn('ev.key === "Escape"', app_js)
        self.assertIn("setFocusMode(false)", app_js)
        self.assertIn("setReadinessFilter", app_js)

        self.assertIn('id="toggle-focus-btn"', index_html)
        self.assertIn('id="readiness-filter-panel"', index_html)
        self.assertIn('id="focus-context-header"', index_html)

        self.assertIn(".quote-inline-badge", app_css)
        self.assertIn(".part-history-drawer", app_css)
        self.assertIn(".readiness-filter-panel", app_css)
        self.assertIn(".focus-context-header", app_css)
        self.assertIn(".outline-pane.focus-mode-active", app_css)
        self.assertIn(".rollup-eval-btn", app_css)
        self.assertIn(".rollup-ai-summary", app_css)

        # Verify balanced brackets/braces/parens/quotes/template-literals across every JS file
        for p in sorted(js_dir.glob("*.js")):
            self._assert_balanced_js_delimiters(p.name, p.read_text(encoding="utf-8"))

    def _assert_balanced_js_delimiters(self, filename: str, src: str) -> None:
        """Lexically scan ES2022 JS source to verify balanced (), [], {}, strings, and `${...}`."""
        stack: list[str] = []
        i = 0
        n = len(src)
        pairs = {")": "(", "]": "[", "}": "{"}

        def prev_non_space(idx: int) -> str:
            j = idx - 1
            while j >= 0 and src[j].isspace():
                j -= 1
            return src[j] if j >= 0 else ""

        while i < n:
            top = stack[-1] if stack else ""
            ch = src[i]

            # Inside template literal text mode
            if top == "`":
                if ch == "\\":
                    i += 2
                    continue
                if ch == "`":
                    stack.pop()
                    i += 1
                    continue
                if ch == "$" and i + 1 < n and src[i + 1] == "{":
                    stack.append("${")
                    i += 2
                    continue
                i += 1
                continue

            # Line comment
            if ch == "/" and i + 1 < n and src[i + 1] == "/":
                nl = src.find("\n", i + 2)
                i = n if nl == -1 else nl + 1
                continue

            # Block comment
            if ch == "/" and i + 1 < n and src[i + 1] == "*":
                end = src.find("*/", i + 2)
                self.assertNotEqual(end, -1, f"Unclosed block comment in {filename}")
                i = end + 2
                continue

            # Single or double quoted string
            if ch in ("'", '"'):
                quote = ch
                i += 1
                while i < n:
                    if src[i] == "\\":
                        i += 2
                        continue
                    if src[i] == quote:
                        break
                    self.assertNotEqual(src[i], "\n", f"Unclosed string literal in {filename}")
                    i += 1
                self.assertLess(i, n, f"Unclosed string literal in {filename}")
                i += 1
                continue

            # Regex literal (heuristic after `(`, `=`, `:`, `,`, `!`, `&`, `|`, `?`, `[`, `{`, `;`, `return`)
            if ch == "/" and prev_non_space(i) in ("(", "=", ":", ",", "!", "&", "|", "?", "[", "{", ";"):
                i += 1
                in_char_class = False
                while i < n:
                    if src[i] == "\\":
                        i += 2
                        continue
                    if src[i] == "[":
                        in_char_class = True
                    elif src[i] == "]":
                        in_char_class = False
                    elif src[i] == "/" and not in_char_class:
                        break
                    i += 1
                self.assertLess(i, n, f"Unclosed regex literal in {filename}")
                i += 1
                continue

            if ch == "`":
                stack.append("`")
                i += 1
                continue

            if ch in ("(", "[", "{"):
                stack.append(ch)
                i += 1
                continue

            if ch in (")", "]", "}"):
                self.assertTrue(stack, f"Unexpected '{ch}' in {filename} at offset {i}")
                if ch == "}" and stack[-1] == "${":
                    stack.pop()
                else:
                    expected = pairs[ch]
                    actual = stack.pop()
                    self.assertEqual(
                        actual,
                        expected,
                        f"Mismatched '{ch}' (opened '{actual}') in {filename} at offset {i}",
                    )
                i += 1
                continue

            i += 1

        self.assertEqual(stack, [], f"Unclosed delimiters {stack} in {filename}")

    def test_http_part_split_merge_bridge_parse_outline_templates_and_annotated_exports(self) -> None:
        llm_mode = {"bridge": "ok", "outline": "ok"}

        def llm_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> Any:
            user_msg = body["messages"][1]["content"]
            if "INSERTION PLACEMENT:" in user_msg:
                if llm_mode["bridge"] == "fail":
                    return (500, json.dumps({"error": "simulated bridge outage"}))
                return json.dumps(
                    {
                        "job": "AI bridge: connect Leibniz Equivalence directly to hole indeterminism.",
                        "example_text": "Consequently, rejecting Leibniz Equivalence forces indeterminism inside H.",
                    }
                )
            if "RAW OUTLINE / NOTES TO PARSE" in user_msg:
                if llm_mode["outline"] == "bad_json":
                    return json.dumps({"sections": []})  # violates strict non-empty sections schema
                if llm_mode["outline"] == "fail":
                    return (503, json.dumps({"error": "upstream busy"}))
                return json.dumps(
                    {
                        "title": "AI Parsed Space-Time Paper",
                        "thesis": "AI extracted thesis.",
                        "sections": [
                            {
                                "title": "1. AI Section One",
                                "job": "AI section job.",
                                "paragraphs": [
                                    {
                                        "job": "AI paragraph job.",
                                        "parts": [
                                            {"job": "AI Part 1 job.", "example_text": "", "draft_text": ""},
                                            {"job": "AI Part 2 job.", "example_text": "", "draft_text": ""},
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                )
            return json.dumps({"status": "green", "summary": "OK", "rationale": "OK", "citations": []})

        with (
            MockLLMServer(responder=llm_responder) as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv,
        ):
            # 1. GET /api/templates & POST /api/papers/sample (all 3 templates + 400 on unknown)
            t_st, t_res = srv.request_json("GET", "/api/templates")
            self.assertEqual(t_st, 200)
            self.assertEqual(t_res["default_template"], "hole_argument")
            self.assertEqual(
                [tpl["id"] for tpl in t_res["templates"]],
                ["hole_argument", "newtons_bucket", "relativity_eternalism"],
            )

            s_def_st, s_def = srv.request_json("POST", "/api/papers/sample")
            self.assertEqual(s_def_st, 201)
            self.assertEqual(s_def["template_id"], "hole_argument")
            self.assertEqual(s_def["part_count"], 18)

            s_bkt_st, s_bkt = srv.request_json(
                "POST", "/api/papers/sample", {"template": "newtons_bucket"}
            )
            self.assertEqual(s_bkt_st, 201)
            self.assertEqual(s_bkt["template_id"], "newtons_bucket")
            self.assertEqual(len(s_bkt["sections"]), 3)
            self.assertEqual(s_bkt["part_count"], 18)

            s_rel_st, s_rel = srv.request_json(
                "POST", "/api/papers/sample", {"template": "relativity_eternalism"}
            )
            self.assertEqual(s_rel_st, 201)
            self.assertEqual(s_rel["template_id"], "relativity_eternalism")
            self.assertEqual(len(s_rel["sections"]), 3)
            self.assertEqual(s_rel["part_count"], 18)

            bad_tpl_st, _ = srv.request_json(
                "POST", "/api/papers/sample", {"template": "quantum_bogus"}
            )
            self.assertEqual(bad_tpl_st, 400)

            # 2. Split / Merge / Insert-Bridge over HTTP
            paper_id = s_bkt["id"]
            sec0 = s_bkt["sections"][0]
            para0 = sec0["paragraphs"][0]
            pt0 = para0["parts"][0]
            pt1 = para0["parts"][1]
            pt2 = para0["parts"][2]
            other_para_pt = sec0["paragraphs"][1]["parts"][0]

            # Out-of-range split -> 400; missing part -> 404
            bad_sp_st, _ = srv.request_json(
                "POST", f"/api/parts/{pt0['id']}/split", {"sentence_index": 99}
            )
            self.assertEqual(bad_sp_st, 400)
            miss_sp_st, _ = srv.request_json("POST", "/api/parts/999999/split", {})
            self.assertEqual(miss_sp_st, 404)

            # Valid split on pt0 (2 sentences -> 1 + 1)
            sp_st, sp_res = srv.request_json(
                "POST", f"/api/parts/{pt0['id']}/split", {"sentence_index": 1}
            )
            self.assertEqual(sp_st, 200)
            split_right = sp_res["right_part"]
            self.assertEqual(sp_res["left_part"]["sentence_count"], 1)
            self.assertEqual(split_right["sentence_count"], 1)
            self.assertEqual(sp_res["paragraph_rollup"]["total_parts"], 4)

            # Attach reading to split_right, merge back into pt0 -> reading preserved on pt0!
            r_st, r_part = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "part",
                    "scope_id": split_right["id"],
                    "kind": "pages",
                    "doc_id": "newton-1687",
                    "doc_title": "Newton (1687) & Scholium",
                    "locator": "p. 10",
                    "content_text": "Scholium extract.",
                    "pull": False,
                },
            )
            self.assertEqual(r_st, 201)

            # Non-adjacent & cross-paragraph merge -> 400
            bad_m1, _ = srv.request_json(
                "POST", f"/api/parts/{pt0['id']}/merge", {"target_part_id": pt2["id"]}
            )
            self.assertEqual(bad_m1, 400)
            bad_m2, _ = srv.request_json(
                "POST", f"/api/parts/{pt0['id']}/merge", {"target_part_id": other_para_pt["id"]}
            )
            self.assertEqual(bad_m2, 400)

            mg_st, mg_res = srv.request_json(
                "POST", f"/api/parts/{split_right['id']}/merge", {"direction": "prev"}
            )
            self.assertEqual(mg_st, 200)
            self.assertEqual(mg_res["surviving_part_id"], pt0["id"])
            self.assertEqual(mg_res["rebound_readings_count"], 1)
            _, reading_after = srv.request_json("GET", f"/api/readings/{r_part['id']}")
            self.assertEqual(reading_after["scope_id"], pt0["id"])

            # Insert-bridge deterministic (no API key yet)
            br_det_st, br_det = srv.request_json(
                "POST", f"/api/parts/{pt0['id']}/insert-bridge", {"placement": "after"}
            )
            self.assertEqual(br_det_st, 201)
            self.assertEqual(br_det["source"], "deterministic")
            self.assertEqual(br_det["part"]["position"], 1)

            # Invalid bridge placement -> 400
            bad_br_st, _ = srv.request_json(
                "POST", f"/api/parts/{pt0['id']}/insert-bridge", {"placement": "sideways"}
            )
            self.assertEqual(bad_br_st, 400)

            # Configure LLM key and test AI insert-bridge + AI fallback
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": "mock-oai-cred-bridge-parse"},
                },
            )
            br_ai_st, br_ai = srv.request_json(
                "POST",
                f"/api/parts/{pt0['id']}/insert-bridge",
                {"placement": "before", "use_ai": True},
            )
            self.assertEqual(br_ai_st, 201)
            self.assertEqual(br_ai["source"], "ai")
            self.assertIn("AI bridge:", br_ai["part"]["job"])
            self.assertEqual(br_ai["part"]["position"], 0)

            llm_mode["bridge"] = "fail"
            br_fb_st, br_fb = srv.request_json(
                "POST",
                f"/api/parts/{pt0['id']}/insert-bridge",
                {"placement": "after", "use_ai": True},
            )
            self.assertEqual(br_fb_st, 201)
            self.assertEqual(br_fb["source"], "deterministic_fallback")
            self.assertTrue(br_fb["warning"])

            # 3. POST /api/papers/{id}/parse-outline: preview vs apply, AI vs deterministic vs auto fallback
            raw_notes = (
                "I. First Messy Section\n"
                "  A. First argument block\n"
                "    - First bullet step.\n"
                "    - Second bullet step.\n"
                "II. Second Messy Section\n"
                "  Prose note sentence one. Prose note sentence two.\n"
            )
            # Safe preview (default apply=False) must NOT mutate DB
            pre_parts_count = srv.request_json("GET", f"/api/papers/{paper_id}")[1]["part_count"]
            pv_st, pv_res = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {"raw_text": raw_notes, "mode": "deterministic"},
            )
            self.assertEqual(pv_st, 200)
            self.assertFalse(pv_res["applied"])
            self.assertIsNone(pv_res["paper"])
            self.assertEqual(pv_res["parser_used"], "deterministic")
            self.assertEqual(pv_res["summary"], {"section_count": 2, "paragraph_count": 2, "part_count": 4})
            self.assertEqual(srv.request_json("GET", f"/api/papers/{paper_id}")[1]["part_count"], pre_parts_count)

            # AI mode succeeds when valid JSON returned
            ai_pv_st, ai_pv = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {"content": raw_notes, "mode": "ai", "apply": False},
            )
            self.assertEqual(ai_pv_st, 200)
            self.assertEqual(ai_pv["parser_used"], "ai")
            self.assertEqual(ai_pv["summary"]["part_count"], 2)

            # Explicit mode="ai" rejects malformed AI JSON with 502; mode="auto" falls back gracefully!
            llm_mode["outline"] = "bad_json"
            bad_ai_st, _ = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {"raw_text": raw_notes, "mode": "ai", "apply": False},
            )
            self.assertEqual(bad_ai_st, 502)

            auto_fb_st, auto_fb = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {"raw_text": raw_notes, "mode": "auto", "apply": False},
            )
            self.assertEqual(auto_fb_st, 200)
            self.assertEqual(auto_fb["parser_used"], "deterministic")
            self.assertEqual(auto_fb["fallback_reason"], "llm_schema_error")
            self.assertTrue(auto_fb["warning"])

            # Attach a paper-scoped reading alongside our part-scoped reading r_part, then apply replace!
            _, r_root = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": paper_id,
                    "kind": "pages",
                    "doc_id": "earman-1989",
                    "doc_title": "Earman (1989) & Space-Time",
                    "locator": "p. 46",
                    "content_text": "Root reading extract.",
                    "pull": False,
                },
            )

            # Apply append using previewed parsed_tree
            app_st, app_res = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {
                    "parsed_tree": ai_pv["parsed_tree"],
                    "strategy": "append",
                    "apply": True,
                },
            )
            self.assertEqual(app_st, 200)
            self.assertTrue(app_res["applied"])
            self.assertEqual(app_res["parser_used"], "parsed_tree")
            self.assertEqual(len(app_res["paper"]["sections"]), 4)

            # Apply replace -> removes section/paragraph/part readings while preserving paper-scoped reading!
            rep_st, rep_res = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {
                    "raw_text": raw_notes,
                    "mode": "deterministic",
                    "strategy": "replace",
                    "apply": True,
                },
            )
            self.assertEqual(rep_st, 200)
            self.assertTrue(rep_res["applied"])
            self.assertEqual(rep_res["deleted_scoped_readings"], 1)
            self.assertEqual(len(rep_res["paper"]["sections"]), 2)
            self.assertEqual([r["id"] for r in rep_res["paper"]["readings"]], [r_root["id"]])

            # 4. Annotated vs Clean Markdown & LaTeX exports with PDF Library footnotes over HTTP
            first_part_id = rep_res["paper"]["sections"][0]["paragraphs"][0]["parts"][0]["id"]
            srv.request_json(
                "PATCH",
                f"/api/parts/{first_part_id}",
                {"draft_text": "Newton's bucket shows 100% inertial & affine_structure."},
            )
            md_ann_st, md_ann_hdrs, md_ann_bytes = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=markdown&mode=annotated&include_footnotes=1",
            )
            self.assertEqual(md_ann_st, 200)
            self.assertIn("-annotated.md", md_ann_hdrs["content-disposition"])
            md_ann_txt = md_ann_bytes.decode("utf-8")
            self.assertIn("> **Thesis:**", md_ann_txt)
            self.assertIn("#### Part 1.1.1", md_ann_txt)
            self.assertIn("[^1]: Earman (1989) & Space-Time, p. 46", md_ann_txt)

            tex_ann_st, tex_ann_hdrs, tex_ann_bytes = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=latex&mode=annotated&include_footnotes=1",
            )
            self.assertEqual(tex_ann_st, 200)
            self.assertIn("-annotated.tex", tex_ann_hdrs["content-disposition"])
            tex_ann_txt = tex_ann_bytes.decode("utf-8")
            self.assertIn(r"\textbf{Thesis:}", tex_ann_txt)
            self.assertIn(r"100\% inertial \& affine\_structure.", tex_ann_txt)
            self.assertIn(r"\footnote{Earman (1989) \& Space-Time, p. 46}", tex_ann_txt)

            bad_exp_st, _, _ = srv.request("GET", f"/api/papers/{paper_id}/export?format=markdown&mode=bogus")
            self.assertEqual(bad_exp_st, 400)

            # 5. Template hyphen slugs, POST /api/papers/from-template, and mode=manuscript export alias
            for slug, expected_id in (
                ("hole-argument", "hole_argument"),
                ("newtons-bucket", "newtons_bucket"),
                ("relativity-eternalism", "relativity_eternalism"),
            ):
                ft_st, ft_paper = srv.request_json(
                    "POST", "/api/papers/from-template", {"template": slug}
                )
                self.assertEqual(ft_st, 201)
                self.assertEqual(ft_paper["template_id"], expected_id)
                self.assertEqual(ft_paper["part_count"], 18)

            self.assertEqual(
                srv.request_json("POST", "/api/papers/from-template", {"template": "bogus-tpl"})[0],
                400,
            )
            self.assertEqual(srv.request_json("GET", "/api/papers/from-template")[0], 405)
            self.assertEqual(srv.request_json("GET", "/api/papers/sample")[0], 405)

            clean_md_st, _, clean_md_bytes = srv.request(
                "GET", f"/api/papers/{paper_id}/export?format=markdown&mode=clean"
            )
            ms_md_st, ms_md_hdrs, ms_md_bytes = srv.request(
                "GET", f"/api/papers/{paper_id}/export?format=markdown&mode=manuscript"
            )
            self.assertEqual((clean_md_st, ms_md_st), (200, 200))
            self.assertEqual(ms_md_bytes, clean_md_bytes)
            self.assertNotIn("-annotated.md", ms_md_hdrs["content-disposition"])

            clean_tex_st, _, clean_tex_bytes = srv.request(
                "GET", f"/api/papers/{paper_id}/export?format=latex&mode=clean"
            )
            ms_tex_st, ms_tex_hdrs, ms_tex_bytes = srv.request(
                "GET", f"/api/papers/{paper_id}/export?format=latex&mode=manuscript"
            )
            self.assertEqual((clean_tex_st, ms_tex_st), (200, 200))
            self.assertEqual(ms_tex_bytes, clean_tex_bytes)
            self.assertNotIn("-annotated.tex", ms_tex_hdrs["content-disposition"])

    def test_http_suggest_readings_and_verify_quotes_endpoints_and_error_contracts(self) -> None:
        with (
            MockLibraryServer(password="http-suggest-pw") as lib_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, tree = srv.request_json("GET", f"/api/papers/{paper_id}")
            sec0 = tree["sections"][0]
            part0 = sec0["paragraphs"][0]["parts"][0]
            part_id = part0["id"]

            # 1. Pre-configuration error contracts: 404 missing part, 400 Library unconfigured, 405 wrong method
            st_404_sr, _ = srv.request_json("POST", "/api/parts/999999/suggest-readings", {})
            self.assertEqual(st_404_sr, 404)
            st_400_sr, err_400_sr = srv.request_json(
                "POST", f"/api/parts/{part_id}/suggest-readings", {}
            )
            self.assertEqual(st_400_sr, 400)
            self.assertEqual(err_400_sr["code"], "library_not_configured")
            st_405_sr, _ = srv.request_json("GET", f"/api/parts/{part_id}/suggest-readings")
            self.assertEqual(st_405_sr, 405)

            st_404_vq, _ = srv.request_json("POST", "/api/parts/999999/verify-quotes", {})
            self.assertEqual(st_404_vq, 404)
            st_405_vq, _ = srv.request_json("GET", f"/api/parts/{part_id}/verify-quotes")
            self.assertEqual(st_405_vq, 405)

            # Input validation errors (400)
            st_bad_page, _ = srv.request_json(
                "POST", f"/api/parts/{part_id}/verify-quotes", {"page": 0}
            )
            self.assertEqual(st_bad_page, 400)
            st_bad_limit, _ = srv.request_json(
                "POST", f"/api/parts/{part_id}/suggest-readings", {"limit": 0}
            )
            self.assertEqual(st_bad_limit, 400)
            st_bad_terms, _ = srv.request_json(
                "POST", f"/api/parts/{part_id}/suggest-readings", {"terms": 123}
            )
            self.assertEqual(st_bad_terms, 400)

            # 2. Configure PDF Library only (ZERO LLM API keys!) and draft quotes + >3 sentences
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "library_url": lib_srv.base_url,
                    "library_password": "http-suggest-pw",
                },
            )
            draft_text = (
                'Earman and Norton hold that "Diffeomorphic models represent the same physical situation." '
                'A near version says "Diffeomorphic models represent a similar physical situation." '
                'An invented claim says "Spacetime points vanish whenever observers blink twice." '
                "A fourth sentence pushes this Part over the three-sentence budget."
            )
            p_st, patched = srv.request_json(
                "PATCH", f"/api/parts/{part_id}", {"draft_text": draft_text}
            )
            self.assertEqual(p_st, 200)
            self.assertEqual(patched["sentence_count"], 4)

            # Confirm paper tree reports over_budget_part_count accurately for Readiness filter
            _, tree_over = srv.request_json("GET", f"/api/papers/{paper_id}")
            self.assertGreaterEqual(tree_over["over_budget_part_count"], 1)

            # Verify quotes before any readings attached -> 200 with unverified badges (zero LLM calls)
            vq0_st, vq0 = srv.request_json("POST", f"/api/parts/{part_id}/verify-quotes", {})
            self.assertEqual(vq0_st, 200)
            self.assertEqual(vq0["quote_count"], 3)
            self.assertEqual(vq0["status_counts"]["unverified"], 3)

            # Attach earman-norton-1987 page 12 at Section scope
            att_st, _ = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "section",
                    "scope_id": sec0["id"],
                    "kind": "pages",
                    "doc_id": "earman-norton-1987",
                    "doc_title": "Earman & Norton (1987)",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(att_st, 201)

            # 3. Verify quotes against attached Library docs via HTTP (zero LLM calls, preserves accuracy_status)
            vq1_st, vq1 = srv.request_json("POST", f"/api/parts/{part_id}/verify-quotes", {})
            self.assertEqual(vq1_st, 200)
            self.assertFalse(vq1["stale"])
            self.assertTrue(vq1["persisted"])
            self.assertIsNotNone(vq1["quote_verified_at"])
            self.assertEqual(
                [q["best_match"] for q in vq1["quote_verifications"]],
                ["exact", "near", "not_found"],
            )
            self.assertEqual(vq1["part"]["accuracy_status"], "ungraded")
            self.assertEqual(vq1["part"]["last_graded_hash"], "")

            # 4. Suggest readings via HTTP -> returns attachable passages with already_attached flags
            sr1_st, sr1 = srv.request_json("POST", f"/api/parts/{part_id}/suggest-readings", {})
            self.assertEqual(sr1_st, 200)
            self.assertTrue(sr1["terms"])
            self.assertEqual(sr1["warnings"], [])
            earman_items = [s for s in sr1["suggestions"] if s["doc_id"] == "earman-norton-1987"]
            maudlin_items = [s for s in sr1["suggestions"] if s["doc_id"] == "maudlin-1988"]
            self.assertTrue(earman_items)
            self.assertTrue(maudlin_items)
            self.assertTrue(all(s["already_attached"] for s in earman_items))
            self.assertTrue(all(not s["already_attached"] for s in maudlin_items))

            # One-click attach of a suggested passage to Part scope via HTTP
            att_sugg_st, att_sugg = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    **maudlin_items[0]["attach_payload"],
                    "scope_type": "part",
                    "scope_id": part_id,
                },
            )
            self.assertEqual(att_sugg_st, 201)
            self.assertEqual(att_sugg["doc_id"], "maudlin-1988")

            # 5. Concordance failure on one doc degrades gracefully with non-fatal warning over HTTP
            lib_srv.fail_concordance_docs = {"maudlin-1988"}
            sr2_st, sr2 = srv.request_json(
                "POST",
                f"/api/parts/{part_id}/suggest-readings",
                {"query": "Leibniz Equivalence metric essentialism"},
            )
            self.assertEqual(sr2_st, 200)
            self.assertEqual(len(sr2["warnings"]), 1)
            self.assertEqual(sr2["warnings"][0]["stage"], "concordance")
            self.assertEqual(sr2["warnings"][0]["doc_id"], "maudlin-1988")
            self.assertTrue(sr2["suggestions"])

    def test_strict_boolean_validation_and_http_degraded_redaction_and_merge_evals(self) -> None:
        secret_oai = "mock-oai-cred-http-degraded-9001"
        secret_pw = "pw-http-degraded-lib-9002"

        def failing_llm(provider: str, model: str, headers: dict[str, Any], body: dict[str, Any]) -> Any:
            return 500, json.dumps({"error": f"Upstream leaked {secret_oai} and {secret_pw}"})

        with (
            MockLLMServer(responder=failing_llm) as llm_srv,
            MockLibraryServer(password=secret_pw) as lib_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": secret_oai},
                    "library_url": lib_srv.base_url,
                    "library_password": secret_pw,
                },
            )
            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            orig_sec_count = len(paper["sections"])
            para0 = paper["sections"][0]["paragraphs"][0]
            pt0_id = para0["parts"][0]["id"]
            pt1_id = para0["parts"][1]["id"]
            orig_para_parts = len(para0["parts"])

            # 1. Strict boolean validation (400 on 'false', 'true', 0, 1, None) on all 3 endpoints
            for bad_bool in ("false", "true", 0, 1, None):
                st_po, err_po = srv.request_json(
                    "POST",
                    f"/api/papers/{paper_id}/parse-outline",
                    {
                        "raw_text": "I. New Sec\n  - Only bullet.",
                        "mode": "deterministic",
                        "strategy": "replace",
                        "apply": bad_bool,
                    },
                )
                self.assertEqual(st_po, 400, f"Expected 400 for apply={bad_bool!r}")
                self.assertEqual(err_po["code"], "validation_error")

                st_br, err_br = srv.request_json(
                    "POST",
                    f"/api/parts/{pt0_id}/insert-bridge",
                    {"placement": "after", "use_ai": bad_bool},
                )
                self.assertEqual(st_br, 400, f"Expected 400 for use_ai={bad_bool!r}")
                self.assertEqual(err_br["code"], "validation_error")

                st_sr, err_sr = srv.request_json(
                    "POST",
                    f"/api/parts/{pt0_id}/suggest-readings",
                    {"include_concordance": bad_bool},
                )
                self.assertEqual(st_sr, 400, f"Expected 400 for include_concordance={bad_bool!r}")
                self.assertEqual(err_sr["code"], "validation_error")

            # Confirm none of the rejected requests mutated the paper or inserted bridge parts!
            _, paper_after_bad = srv.request_json("GET", f"/api/papers/{paper_id}")
            self.assertEqual(len(paper_after_bad["sections"]), orig_sec_count)
            self.assertEqual(len(paper_after_bad["sections"][0]["paragraphs"][0]["parts"]), orig_para_parts)

            # Valid boolean `include_concordance: False` succeeds cleanly without calling concordance
            sr_ok_st, sr_ok = srv.request_json(
                "POST",
                f"/api/parts/{pt0_id}/suggest-readings",
                {"include_concordance": False},
            )
            self.assertEqual(sr_ok_st, 200)
            self.assertEqual(sr_ok["warnings"], [])

            # 2. HTTP 200/201 degraded warnings/errors scrub ALL stored secrets (including library_password!)
            br_st, br_res = srv.request_json(
                "POST",
                f"/api/parts/{pt0_id}/insert-bridge",
                {"placement": "after", "use_ai": True},
            )
            self.assertEqual(br_st, 201)
            self.assertEqual(br_res["source"], "deterministic_fallback")
            br_txt = json.dumps(br_res)
            self.assertNotIn(secret_oai, br_txt)
            self.assertNotIn(secret_pw, br_txt)
            self.assertIn("[REDACTED]", br_txt)

            po_st, po_res = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {"raw_text": "I. Test\n  - Note.", "mode": "auto", "apply": False},
            )
            self.assertEqual(po_st, 200)
            self.assertEqual(po_res["parser_used"], "deterministic")
            po_txt = json.dumps(po_res)
            self.assertNotIn(secret_oai, po_txt)
            self.assertNotIn(secret_pw, po_txt)
            self.assertIn("[REDACTED]", po_txt)

            rn_st, rn_res = srv.request_json("POST", "/api/scheduler/run-now", {"force": True})
            self.assertEqual(rn_st, 200)
            rn_txt = json.dumps(rn_res)
            self.assertNotIn(secret_oai, rn_txt)
            self.assertNotIn(secret_pw, rn_txt)
            self.assertIn("[REDACTED]", rn_txt)

            # 3. HTTP merge preserves evaluation_runs on surviving part and returns rebound_evaluations_count
            assert srv.app is not None
            srv.app.db.record_accuracy_evaluation(
                paper_id=paper_id,
                part_id=pt1_id,
                graded_hash="http-merge-eval-hash",
                draft_snapshot="Part 1 draft snapshot",
                job_snapshot="Part 1 job",
                provider="openai",
                model="gpt-4.1",
                status="green",
                summary="Absorbed evaluation run",
                rationale="Must survive HTTP merge.",
                citations=[],
                quote_verifications=[],
                trigger_source="manual",
            )
            # Delete the bridge part we just inserted between pt0 and pt1 so pt0 & pt1 are adjacent again
            srv.request_json("DELETE", f"/api/parts/{br_res['part']['id']}")
            mg_st, mg_res = srv.request_json(
                "POST", f"/api/parts/{pt1_id}/merge", {"direction": "prev"}
            )
            self.assertEqual(mg_st, 200)
            self.assertEqual(mg_res["surviving_part_id"], pt0_id)
            self.assertEqual(mg_res["rebound_evaluations_count"], 1)
            self.assertEqual(mg_res["part"]["evaluation_count"], 1)
            ev_st, ev_res = srv.request_json("GET", f"/api/parts/{pt0_id}/evaluations")
            self.assertEqual(ev_st, 200)
            self.assertEqual(len(ev_res["evaluations"]), 1)
            self.assertEqual(ev_res["evaluations"][0]["summary"], "Absorbed evaluation run")

    def test_cli_python_m_gloss_subprocess_startup_and_clean_sigterm_shutdown(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory(prefix="gloss-cli-test-") as tmpdir:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "gloss",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--data-dir",
                    tmpdir,
                ],
                cwd=str(repo_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                startup_line = proc.stdout.readline().strip()
                m = re.search(r"http://(127\.0\.0\.1:\d+)", startup_line)
                self.assertIsNotNone(m, f"Unexpected startup output: {startup_line}")
                assert m is not None
                addr = m.group(1)

                with urllib.request.urlopen(f"http://{addr}/api/health", timeout=5.0) as resp:
                    self.assertEqual(resp.getcode(), 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(health["status"], "ok")

                proc.send_signal(signal.SIGTERM)
                exit_code = proc.wait(timeout=5.0)
                self.assertEqual(exit_code, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_end_to_end_http_wave2_features_on_upgraded_wave1_data_directory(self) -> None:
        """Boot GlossHTTPServer over an authentic 0644 Wave-1 directory and execute every Wave-2 HTTP feature."""

        def llm_responder(
            provider: str,
            model: str,
            headers: dict[str, str],
            body: dict[str, Any],
        ) -> Any:
            if provider == "anthropic":
                user_msg = body["messages"][0]["content"]
                if "TARGET PARAGRAPH JOB:" in user_msg:
                    return json.dumps(
                        {
                            "rollup_state": "partial",
                            "summary": "Parts 1-2 substantiate the core exchange; Part 4 conclusion remains unwritten.",
                            "fulfilled_aspects": ["Leibniz Equivalence quoted.", "Maudlin reply summarized."],
                            "remaining_gaps": ["Draft Part 4 structuralist synthesis."],
                            "coherence_note": "Strong exegetical progression.",
                        }
                    )
                if "INSERTION PLACEMENT:" in user_msg:
                    return json.dumps(
                        {
                            "job": "Bridge from Leibniz Equivalence and Maudlin's reply to the red misattribution check.",
                            "example_text": "Before weighing structuralism, we must discard straw-man caricatures.",
                        }
                    )
                return json.dumps(
                    {
                        "job_state": "partial",
                        "fulfilled": ["Quoted Maudlin (1988, p. 86)."],
                        "what_else_to_write": ["Split or trim the fourth sentence."],
                        "sentence_note": "4 sentences exceeds the 3-sentence budget.",
                    }
                )
            return json.dumps(
                {
                    "status": "green",
                    "summary": "Verified.",
                    "rationale": "Consistent.",
                    "citations": [],
                }
            )

        with (
            tempfile.TemporaryDirectory(prefix="gloss-http-wave1-e2e-") as w1_tmp,
            MockLibraryServer(password="wave1-http-lib-pw") as lib_srv,
            MockLLMServer(responder=llm_responder) as llm_srv,
        ):
            fixture = build_authentic_wave1_data_dir(
                w1_tmp,
                llm_base_url=llm_srv.base_url,
                library_base_url=lib_srv.base_url,
                library_password="wave1-http-lib-pw",
                register_library_oauth_on=lib_srv,
            )

            with RunningGlossServer(
                enable_scheduler=False,
                seed_if_empty=True,
                data_dir=fixture["data_dir"],
            ) as srv:
                # 1. Upgraded permissions (0700 dir, 0600 db/wal/shm/secrets), zero duplicate seed paper, masked settings
                st_papers, papers_payload = srv.request_json("GET", "/api/papers")
                self.assertEqual(st_papers, 200)
                self.assertEqual({p["id"] for p in papers_payload["papers"]}, {101, 102})

                st_set, pub_set = srv.request_json("GET", "/api/settings")
                self.assertEqual(st_set, 200)
                self.assertTrue(pub_set["library_connected"])
                self.assertEqual(pub_set["example_slot"], "frontier")
                for secret_val in (
                    *fixture["api_keys"].values(),
                    fixture["library_password"],
                    fixture["oauth_access_token"],
                    fixture["oauth_refresh_token"],
                ):
                    self.assertNotIn(secret_val, json.dumps(pub_set))

                assert srv.app is not None
                with srv.app.db.read_conn() as rconn:
                    rconn.execute("SELECT COUNT(*) FROM papers;").fetchone()
                    for fpath in (
                        fixture["db_path"],
                        Path(f"{fixture['db_path']}-wal"),
                        Path(f"{fixture['db_path']}-shm"),
                        fixture["secrets_path"],
                    ):
                        if fpath.exists():
                            self.assertEqual(stat.S_IMODE(fpath.stat().st_mode), 0o600)

                # 2. Byte-identical Wave-1 grade-hash deduplication on accuracy-sweep (ZERO LLM calls!)
                sw_st, sw_res = srv.request_json(
                    "POST",
                    "/api/papers/101/accuracy-sweep",
                    {"force": False},
                )
                self.assertEqual(sw_st, 200)
                self.assertEqual(sw_res["evaluated_count"], 0)
                self.assertEqual(sw_res["skipped_unchanged_count"], 3)
                self.assertEqual(sw_res["skipped_empty_count"], 1)
                self.assertEqual(len(llm_srv.requests), 0)

                # 3. Multi-run Wave-1 evaluations history endpoint
                ev401_st, ev401 = srv.request_json("GET", "/api/parts/401/evaluations")
                self.assertEqual(ev401_st, 200)
                self.assertEqual([e["id"] for e in ev401["evaluations"]], [603, 602, 601])

                # 4. Zero-LLM verify-quotes using migrated Wave-1 OAuth session, preserving accuracy_status & hash!
                vq_st, vq_res = srv.request_json("POST", "/api/parts/401/verify-quotes", {})
                self.assertEqual(vq_st, 200)
                self.assertEqual(len(llm_srv.requests), 0)
                self.assertEqual(len(lib_srv.login_calls), 0)  # Reused migrated Wave-1 OAuth access_token!
                self.assertEqual(vq_res["quote_verifications"][0]["best_match"], "exact")
                self.assertEqual(vq_res["part"]["accuracy_status"], "green")
                self.assertEqual(vq_res["part"]["last_graded_hash"], fixture["hashes"][401])
                self.assertFalse(vq_res["part"]["accuracy_stale"])

                # 5. Suggest readings on upgraded Wave-1 part + attach
                sr_st, sr_res = srv.request_json("POST", "/api/parts/401/suggest-readings", {})
                self.assertEqual(sr_st, 200)
                self.assertEqual(sr_res["warnings"], [])
                self.assertTrue(
                    any(
                        s["doc_id"] == "earman-norton-1987" and s["already_attached"]
                        for s in sr_res["suggestions"]
                    )
                )

                # 6. SSE coach/stream respecting Wave-1 coach_seq=7 on Part 402
                st_stale, _, resp_stale = srv.open_sse(
                    "POST",
                    "/api/parts/402/coach/stream",
                    {"seq": 7},
                )
                try:
                    self.assertEqual(st_stale, 200)
                    stale_evs = list(srv.iter_sse_events(resp_stale))
                finally:
                    resp_stale.close()
                self.assertEqual([ev for ev, _ in stale_evs], ["meta", "stale", "done"])
                self.assertTrue(stale_evs[-1][1]["stale"])
                self.assertEqual(len(llm_srv.requests), 0)

                st_live, _, resp_live = srv.open_sse(
                    "POST",
                    "/api/parts/402/coach/stream",
                    {"seq": 8},
                )
                try:
                    self.assertEqual(st_live, 200)
                    live_evs = list(srv.iter_sse_events(resp_live))
                finally:
                    resp_live.close()
                self.assertEqual(live_evs[0][0], "meta")
                self.assertTrue(any(ev == "delta" for ev, _ in live_evs))
                self.assertEqual(live_evs[-1][0], "done")
                self.assertFalse(live_evs[-1][1]["stale"])
                self.assertEqual(live_evs[-1][1]["part"]["coach_seq"], 8)

                # 7. Paragraph rollup GET & POST (with hash cache deduplication) on Wave-1 Paragraph 301
                rg_st, rg_res = srv.request_json("GET", "/api/paragraphs/301/rollup")
                self.assertEqual(rg_st, 200)
                self.assertEqual(rg_res["rollup"]["over_budget_parts"], 1)

                llm_before_rollup = len(llm_srv.requests)
                rp1_st, rp1_res = srv.request_json("POST", "/api/paragraphs/301/rollup", {})
                self.assertEqual(rp1_st, 200)
                self.assertEqual(rp1_res["source"], "ai")
                self.assertTrue(rp1_res["evaluated"])
                self.assertEqual(len(llm_srv.requests), llm_before_rollup + 1)

                rp2_st, rp2_res = srv.request_json("POST", "/api/paragraphs/301/rollup", {})
                self.assertEqual(rp2_st, 200)
                self.assertTrue(rp2_res["cached"])
                self.assertEqual(len(llm_srv.requests), llm_before_rollup + 1)

                # 8. Split 4-sentence Wave-1 Part 402, then merge Part 402 into Part 401 preserving readings & evaluation_runs
                sp_st, sp_res = srv.request_json(
                    "POST",
                    "/api/parts/402/split",
                    {"sentence_index": 2},
                )
                self.assertEqual(sp_st, 200)
                self.assertEqual(sp_res["left_part"]["sentence_count"], 2)
                self.assertEqual(sp_res["right_part"]["sentence_count"], 2)
                self.assertEqual(len(sp_res["left_part"]["quote_verifications"]), 1)
                self.assertEqual(sp_res["right_part"]["quote_verifications"], [])
                self.assertEqual(
                    srv.request_json("GET", "/api/papers/101")[1]["over_budget_part_count"],
                    0,
                )

                # Merge Part 402 (left half, owning reading 505 and evals 604, 605) into Part 401 (owning reading 504 and evals 601..603)
                mg_st, mg_res = srv.request_json(
                    "POST",
                    "/api/parts/402/merge",
                    {"direction": "prev"},
                )
                self.assertEqual(mg_st, 200)
                self.assertEqual(mg_res["surviving_part_id"], 401)
                self.assertEqual(mg_res["rebound_readings_count"], 1)
                self.assertEqual(mg_res["rebound_evaluations_count"], 2)
                self.assertEqual(mg_res["part"]["evaluation_count"], 5)
                self.assertEqual(len(mg_res["part"]["quote_verifications"]), 2)

                _, evals_merged = srv.request_json("GET", "/api/parts/401/evaluations")
                self.assertEqual(
                    {e["id"] for e in evals_merged["evaluations"]},
                    {601, 602, 603, 604, 605},
                )
                _, readings_401 = srv.request_json("GET", "/api/papers/101/readings?part_id=401")
                self.assertEqual(
                    [r["id"] for r in readings_401["readings"]],
                    [501, 502, 503, 504, 505],
                )

                # 9. Insert-bridge after Part 401
                br_st, br_res = srv.request_json(
                    "POST",
                    "/api/parts/401/insert-bridge",
                    {"placement": "after", "use_ai": True},
                )
                self.assertEqual(br_st, 201)
                self.assertEqual(br_res["source"], "ai")
                self.assertEqual(br_res["part"]["position"], 1)

                # 10. Parse-outline preview & replace on Wave-1 Paper 102 preserving Wave-1 paper reading 506
                outline_102 = (
                    "I. Bucket Mechanics\n"
                    "  A. Initial Spin\n"
                    "    - Flat water during relative rotation.\n"
                    "  B. Co-rotation\n"
                    "    - Concave water at relative rest.\n"
                    "  C. Affine Diagnosis\n"
                    "    - Worldline curvature explains concavity.\n"
                    "  D. Modal Moral\n"
                    "    - Reject both absolute rest and strict relationism.\n"
                )
                pv_st, pv_res = srv.request_json(
                    "POST",
                    "/api/papers/102/parse-outline",
                    {"raw_text": outline_102, "mode": "deterministic", "apply": False},
                )
                self.assertEqual(pv_st, 200)
                self.assertFalse(pv_res["applied"])
                self.assertEqual(pv_res["summary"], {"section_count": 1, "paragraph_count": 4, "part_count": 4})
                self.assertEqual(len(srv.request_json("GET", "/api/papers/102/readings")[1]["readings"]), 4)

                rep_st, rep_res = srv.request_json(
                    "POST",
                    "/api/papers/102/parse-outline",
                    {
                        "raw_text": outline_102,
                        "mode": "deterministic",
                        "strategy": "replace",
                        "apply": True,
                    },
                )
                self.assertEqual(rep_st, 200)
                self.assertTrue(rep_res["applied"])
                self.assertEqual(rep_res["deleted_scoped_readings"], 3)
                self.assertEqual([r["id"] for r in rep_res["paper"]["readings"]], [506])

                # 11. Annotated & clean/manuscript Markdown and LaTeX exports with PDF Library footnotes
                md_st, _, md_bytes = srv.request(
                    "GET",
                    "/api/papers/101/export?format=markdown&mode=annotated&include_footnotes=1",
                )
                self.assertEqual(md_st, 200)
                md_txt = md_bytes.decode("utf-8")
                self.assertIn("Earman & Norton (1987), p. 518", md_txt)
                self.assertIn("Maudlin (1988), p. 86", md_txt)
                body_md, _, defs_md = md_txt.partition("\n---\n")
                for fn_num in re.findall(r"^\[\^(\d+)\]:", defs_md, flags=re.MULTILINE):
                    self.assertIn(f"[^{fn_num}]", body_md)

                tex_st, _, tex_bytes = srv.request(
                    "GET",
                    "/api/papers/101/export?format=latex&mode=annotated&include_footnotes=1",
                )
                self.assertEqual(tex_st, 200)
                tex_txt = tex_bytes.decode("utf-8")
                self.assertIn(r"\footnote{Earman \& Norton (1987), p. 518", tex_txt)
                self.assertIn(r"\footnote{Maudlin (1988), p. 86", tex_txt)
                self.assertIsNone(
                    re.search(r"(?<!\\)[%&$#_]", tex_txt),
                    f"Unescaped LaTeX special character in:\n{tex_txt}",
                )

    def test_adversarial_http_strict_booleans_oauth_degraded_redaction_outline_and_footnotes(
        self,
    ) -> None:
        oai_secret = "mock-oai-cred-adv-http-8101"
        lib_pw = "pw-adv-http-lib-8102"

        with (
            MockLibraryServer(password=lib_pw) as lib_srv,
            MockLLMServer() as llm_srv,
            RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv,
        ):
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_srv.base_url},
                    "fast": {"provider": "openai", "model": "gpt-4.1-mini", "base_url": llm_srv.base_url},
                    "api_keys": {"openai": oai_secret},
                    "library_url": lib_srv.base_url,
                    "library_password": lib_pw,
                },
            )
            # Connect Library over HTTP so live OAuth access_token & refresh_token exist in secrets.json
            c_st, c_res = srv.request_json("POST", "/api/library/connect", {"force_reauth": False})
            self.assertEqual(c_st, 200)
            self.assertTrue(c_res["connected"])
            assert srv.app is not None
            oauth_sess = srv.app.config.get_library_credentials()["oauth_session"]
            access_tok = oauth_sess["access_token"]
            refresh_tok = oauth_sess["refresh_token"]
            all_secrets = (oai_secret, lib_pw, access_tok, refresh_tok)

            _, papers = srv.request_json("GET", "/api/papers")
            paper_id = papers["papers"][0]["id"]
            _, paper = srv.request_json("GET", f"/api/papers/{paper_id}")
            sec0_id = paper["sections"][0]["id"]
            para0_id = paper["sections"][0]["paragraphs"][0]["id"]
            pt0_id = paper["sections"][0]["paragraphs"][0]["parts"][0]["id"]

            # 1. Strict boolean rejection ('false' -> 400 validation_error, zero side effects / zero LLM calls)
            llm_srv.requests.clear()
            boolean_cases = [
                ("POST", f"/api/papers/{paper_id}/parse-outline", {"raw_text": "I. S\n - P", "apply": "false"}),
                ("POST", f"/api/parts/{pt0_id}/insert-bridge", {"use_ai": "false"}),
                ("POST", f"/api/parts/{pt0_id}/suggest-readings", {"include_concordance": "false"}),
                ("POST", f"/api/paragraphs/{para0_id}/rollup", {"use_ai": "false"}),
                ("POST", f"/api/paragraphs/{para0_id}/rollup", {"force": "false"}),
                ("POST", f"/api/papers/{paper_id}/accuracy-sweep", {"force": "false"}),
                ("POST", f"/api/parts/{pt0_id}/accuracy-check", {"force": "false"}),
                ("POST", "/api/scheduler/run-now", {"force": "false"}),
                ("POST", f"/api/papers/{paper_id}/generate-examples", {"only_missing": "false"}),
                ("POST", f"/api/sections/{sec0_id}/generate-examples", {"only_missing": "false"}),
                ("POST", "/api/library/connect", {"force_reauth": "false"}),
            ]
            for method, route, payload in boolean_cases:
                with self.subTest(route=route, payload=payload):
                    b_st, b_err = srv.request_json(method, route, payload)
                    self.assertEqual(b_st, 400)
                    self.assertEqual(b_err["code"], "validation_error")
            self.assertEqual(len(llm_srv.requests), 0)

            # 2. HTTP 200 degraded warnings & persisted SQLite quote details scrub ALL secrets + OAuth tokens
            q_exact = "Diffeomorphic models represent the same physical situation."
            srv.request_json("PATCH", f"/api/parts/{pt0_id}", {"draft_text": f'Earman writes "{q_exact}"'})
            srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "section",
                    "scope_id": sec0_id,
                    "kind": "pages",
                    "doc_id": "earman-norton-1987",
                    "doc_title": "Earman & Norton (1987)",
                    "locator": "p. 518",
                    "content_text": q_exact,
                    "pull": False,
                },
            )

            secret_leak_str = f"tokens=({access_tok},{refresh_tok},{lib_pw},{oai_secret})"

            def leaky_mcp_hook(tool_name: str, args: dict[str, Any]) -> str | None:
                if tool_name == "concordance":
                    raise RuntimeError(f"unused")
                if tool_name == "verify_quote":
                    return json.dumps(
                        {
                            "status": "exact",
                            "doc_id": args.get("doc_id"),
                            "printed_page": "518",
                            "detail": f"EXACT MATCH {secret_leak_str}",
                        }
                    )
                return None

            # Degraded concordance error on suggest-readings + leaky verify_quote detail on verify-quotes
            orig_conc = srv.app.library.concordance
            srv.app.library.concordance = lambda *a, **kw: (_ for _ in ()).throw(  # type: ignore[method-assign]
                srv.app.library._scrub_test_exc(secret_leak_str)
                if hasattr(srv.app.library, "_scrub_test_exc")
                else __import__("gloss.library_mcp", fromlist=["LibraryToolError"]).LibraryToolError(
                    f"Concordance failed {secret_leak_str}"
                )
            )
            lib_srv.tool_hook = leaky_mcp_hook
            try:
                sr_deg_st, sr_deg = srv.request_json("POST", f"/api/parts/{pt0_id}/suggest-readings", {})
                vq_deg_st, vq_deg = srv.request_json("POST", f"/api/parts/{pt0_id}/verify-quotes", {})
                lvq_st, lvq_res = srv.request_json(
                    "POST",
                    "/api/library/verify-quote",
                    {"doc_id": "earman-norton-1987", "quote": q_exact},
                )
            finally:
                srv.app.library.concordance = orig_conc  # type: ignore[method-assign]
                lib_srv.tool_hook = None

            self.assertEqual(sr_deg_st, 200)
            self.assertTrue(sr_deg["warnings"])
            self.assertEqual(vq_deg_st, 200)
            self.assertEqual(lvq_st, 200)

            for http_payload in (json.dumps(sr_deg), json.dumps(vq_deg), json.dumps(lvq_res)):
                for s in all_secrets:
                    self.assertNotIn(s, http_payload)
                self.assertIn("[REDACTED]", http_payload)

            with srv.app.db.read_conn() as rconn:
                persisted_qv = rconn.execute(
                    "SELECT quote_verifications FROM parts WHERE id = ?", (pt0_id,)
                ).fetchone()["quote_verifications"]
            for s in all_secrets:
                self.assertNotIn(s, persisted_qv)
            self.assertIn("[REDACTED]", persisted_qv)

            # 3. HTTP parse-outline on I./A./B./C./D. + mixed Markdown+prose, and empty-section/stale-quote exports
            mixed_outline = (
                "## 1. Mixed Markdown Prose Section\n"
                "### Paragraph 1: First Move\n"
                "First prose sentence on manifold M. Second prose sentence on diffeomorphism d.\n"
                "### Paragraph 2: Second Move\n"
                "- Explicit bullet step.\n"
            )
            po_mix_st, po_mix = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/parse-outline",
                {"raw_text": mixed_outline, "mode": "deterministic", "apply": False},
            )
            self.assertEqual(po_mix_st, 200)
            self.assertEqual(po_mix["summary"], {"section_count": 1, "paragraph_count": 2, "part_count": 3})

            # Edit pt0_id removing q_exact, add an empty jobless section with a section reading, and check HTTP exports
            srv.request_json(
                "PATCH",
                f"/api/parts/{pt0_id}",
                {"draft_text": "Paraphrased without direct quotation."},
            )
            _, empty_sec = srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/sections",
                {"title": "IV. Empty Appendix", "job": "", "init_children": False},
            )
            srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "section",
                    "scope_id": empty_sec["id"],
                    "kind": "pages",
                    "doc_id": "maudlin-1988",
                    "doc_title": "Maudlin (1988)",
                    "locator": "p. 86",
                    "content_text": "Appendix reading.",
                    "pull": False,
                },
            )

            _, _, exp_md_raw = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=markdown&mode=annotated&include_footnotes=1",
            )
            exp_md = exp_md_raw.decode("utf-8")
            self.assertNotIn("verified exact quote", exp_md)
            md_body, _, md_defs = exp_md.partition("\n---\n")
            for num in re.findall(r"^\[\^(\d+)\]:", md_defs, flags=re.MULTILINE):
                self.assertIn(f"[^{num}]", md_body)

            _, _, exp_tex_raw = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=latex&mode=annotated&include_footnotes=1",
            )
            exp_tex = exp_tex_raw.decode("utf-8")
            self.assertNotIn("verified exact quote", exp_tex)
            self.assertIn(r"\section{Empty Appendix}", exp_tex)
            self.assertIn(r"\footnote{Maudlin (1988), p. 86}", exp_tex)

            # 4. HTTP parse-outline on H2+Roman, bulleted A..H->I, H1+intro prose+H3 prose, & empty-para HTTP export
            for outline_name, raw_text, exp_summary in (
                (
                    "h2_then_roman",
                    "## Background\nI. Main Argument\n  - First step.\n",
                    {"section_count": 2, "paragraph_count": 2, "part_count": 2},
                ),
                (
                    "unindented_a_to_i_with_bullets",
                    (
                        "I. Objections\n"
                        "A. First\n  - sub a\n"
                        "B. Second\nC. Third\nD. Fourth\nE. Fifth\nF. Sixth\nG. Seventh\n"
                        "H. Eighth\n  - sub h\n"
                        "I. Ninth\n  - sub i\n"
                        "II. Replies\n  - sub r\n"
                    ),
                    {"section_count": 2, "paragraph_count": 10, "part_count": 10},
                ),
                (
                    "h1_intro_prose_and_h3_prose",
                    (
                        "# Title\n"
                        "Intro sentence one. Intro sentence two.\n\n"
                        "## 1. Setup\n"
                        "### Paragraph 1: Move\n"
                        "Body sentence one. Body sentence two.\n"
                    ),
                    {"section_count": 2, "paragraph_count": 2, "part_count": 4},
                ),
            ):
                with self.subTest(outline_name=outline_name):
                    st_p, res_p = srv.request_json(
                        "POST",
                        f"/api/papers/{paper_id}/parse-outline",
                        {"raw_text": raw_text, "mode": "deterministic", "apply": False},
                    )
                    self.assertEqual(st_p, 200)
                    self.assertEqual(res_p["summary"], exp_summary)

            # Attach a reading to an empty jobless paragraph inside empty_sec and verify BOTH HTTP exports
            _, empty_para = srv.request_json(
                "POST",
                f"/api/sections/{empty_sec['id']}/paragraphs",
                {"job": "", "init_children": False},
            )
            srv.request_json(
                "POST",
                f"/api/papers/{paper_id}/readings",
                {
                    "scope_type": "paragraph",
                    "scope_id": empty_para["id"],
                    "kind": "pages",
                    "doc_id": "putnam-1967",
                    "doc_title": "Putnam (1967)",
                    "locator": "p. 242",
                    "content_text": "Empty para reading.",
                    "pull": False,
                },
            )
            # Also unquote q_exact in pt0_id (keeping exact words without quotes) -> still NO phantom verified quote!
            srv.request_json(
                "PATCH",
                f"/api/parts/{pt0_id}",
                {"draft_text": f"Earman claims that {q_exact}"},
            )

            _, _, exp_md2_raw = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=markdown&mode=annotated&include_footnotes=1",
            )
            exp_md2 = exp_md2_raw.decode("utf-8")
            self.assertNotIn("verified exact quote", exp_md2)
            self.assertIn("Putnam (1967), p. 242", exp_md2)
            md2_body, _, md2_defs = exp_md2.partition("\n---\n")
            for num in re.findall(r"^\[\^(\d+)\]:", md2_defs, flags=re.MULTILINE):
                self.assertIn(f"[^{num}]", md2_body)

            _, _, exp_tex2_raw = srv.request(
                "GET",
                f"/api/papers/{paper_id}/export?format=latex&mode=annotated&include_footnotes=1",
            )
            exp_tex2 = exp_tex2_raw.decode("utf-8")
            self.assertNotIn("verified exact quote", exp_tex2)
            self.assertIn(r"\footnote{Maudlin (1988), p. 86}", exp_tex2)
            self.assertIn(r"\footnote{Putnam (1967), p. 242}", exp_tex2)
            self.assertIsNone(re.search(r"(?<!\\)[%&$#_]", exp_tex2))


if __name__ == "__main__":
    unittest.main()
