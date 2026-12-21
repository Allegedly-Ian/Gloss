"""End-to-end HTTP route, secret masking, static UI asset, and path-traversal security tests."""

from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from gloss.server import STATIC_DIR
from tests.helpers import MockLibraryServer, MockLLMServer, RunningGlossServer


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

    def test_settings_secret_masking_and_non_destructive_updates(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=False) as srv:
            raw_gem_key = "AIzaSySecretGeminiKey9876"
            raw_pw = "ultra-secret-lib-pw"
            raw_bearer = "bearer-secret-tok-4321"

            st, updated = srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "frontier": {"provider": "gemini", "model": "gemini-2.5-pro"},
                    "fast": {"provider": "anthropic", "model": "claude-3-5-haiku-latest"},
                    "api_keys": {"gemini": raw_gem_key, "anthropic": "sk-ant-5555"},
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
                    "api_keys": {"openai": "sk-http-test-key"},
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
        self.assertIn("AbortController", editor_js)
        self.assertIn("650", editor_js)
        self.assertIn(r"\u2014", sentences_js)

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


if __name__ == "__main__":
    unittest.main()
