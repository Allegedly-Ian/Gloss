"""Regression tests for confirmed Audit_0001 through Audit_0005 security, race, protocol, and UX fixes."""

from __future__ import annotations

import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from gloss.config import ConfigStore, resolve_data_paths, validate_http_url
from gloss.db import Database, ValidationError, compute_paragraph_job_rollup
from gloss.export import render_paper_latex, render_paper_markdown
from gloss.library_mcp import (
    LibraryAuthError,
    LibraryError,
    LibraryMCPClient,
    interpret_verify_quote_result,
    parse_sse_jsonrpc_response,
)
from gloss.llm import LLMClient, LLMConfigError, LLMError, LLMStreamCancelled
from gloss.outline_io import parse_outline, parse_raw_outline_deterministic
from gloss.scheduler import AccuracyScheduler
from gloss.seed import ensure_seeded, seed_sample_paper
from gloss.server import MAX_JSON_BODY_BYTES
from gloss.services import (
    AccuracyService,
    CoachService,
    ReadingService,
    _parse_library_search_hits,
    _reading_covers_page,
    extract_scholarly_terms,
)
from gloss.text_metrics import count_academic_sentences, split_academic_sentences
from tests.helpers import (
    MockLibraryServer,
    MockLLMServer,
    RunningGlossServer,
    _QuietThreadingHTTPServer,
)


class Audit0001DbConfigSeedTests(unittest.TestCase):
    def test_concurrent_secrets_writes_preserve_updates_and_0600_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gloss-a1-sec-") as td:
            db = Database(Path(td) / "gloss.db")
            try:
                stores = [ConfigStore(db, Path(td) / "secrets.json") for _ in range(6)]
                errors: list[Exception] = []

                def worker(idx: int) -> None:
                    try:
                        for j in range(5):
                            stores[idx].update_settings(
                                {
                                    "api_keys": {
                                        "gemini": f"gem-key-{idx}-{j}" if idx % 3 == 0 else None,
                                        "anthropic": f"ant-key-{idx}-{j}" if idx % 3 == 1 else None,
                                        "openai": f"oai-key-{idx}-{j}" if idx % 3 == 2 else None,
                                    }
                                }
                            )
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=10.0)

                self.assertEqual(errors, [])
                sec_path = Path(td) / "secrets.json"
                mode = stat.S_IMODE(os.stat(sec_path).st_mode)
                self.assertEqual(mode, 0o600)
                pub = stores[0].get_public_settings()
                self.assertTrue(pub["providers"]["gemini"]["has_key"])
                self.assertTrue(pub["providers"]["anthropic"]["has_key"])
                self.assertTrue(pub["providers"]["openai"]["has_key"])
            finally:
                db.close()

    def test_url_scheme_validation_bool_rejection_secret_redaction_and_library_host_switch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="gloss-a1-cfg-") as td:
            db = Database(Path(td) / "gloss.db")
            cfg = ConfigStore(db, Path(td) / "secrets.json")
            try:
                for bad_url in (
                    "file:///etc/passwd",
                    "data:text/plain,hello",
                    "https://example.org/path?foo=bar",
                    "https://example.org/path#frag",
                    "https://example.org\r\nX-Inject: 1",
                ):
                    with self.assertRaises(ValueError):
                        validate_http_url(bad_url)
                    with self.assertRaises(ValueError):
                        cfg.update_settings({"library_url": bad_url})
                    with self.assertRaises(ValueError):
                        cfg.update_settings({"frontier": {"base_url": bad_url}})

                # Bool rejected for scheduler_interval_seconds; non-string rejected for api_keys
                with self.assertRaises(ValueError):
                    cfg.update_settings({"scheduler_interval_seconds": True})
                with self.assertRaises(ValueError):
                    cfg.update_settings({"api_keys": {"openai": 12345}})

                # Redaction scrubs raw, percent-encoded, and JSON-escaped secret forms
                tricky = 'pw+with/slash=eq&amp"quote\\bs'
                cfg.update_settings(
                    {
                        "library_url": "https://lib-a.example.org",
                        "library_password": tricky,
                        "library_bearer_token": "tok-host-a-9999",
                    }
                )
                leaked = (
                    f"raw={tricky} "
                    f"pct={urllib.parse.quote(tricky, safe='')} "
                    f"plus={urllib.parse.quote_plus(tricky)} "
                    f"json={json.dumps(tricky)}"
                )
                scrubbed = cfg.redact_all_secrets(leaked)
                self.assertNotIn(tricky, scrubbed)
                self.assertNotIn(urllib.parse.quote(tricky, safe=""), scrubbed)
                self.assertNotIn(urllib.parse.quote_plus(tricky), scrubbed)
                self.assertNotIn(json.dumps(tricky)[1:-1], scrubbed)

                # Switching library_url clears old host's password & bearer token unless newly supplied
                pub_b = cfg.update_settings({"library_url": "https://lib-b.example.org"})
                self.assertEqual(pub_b["library_url"], "https://lib-b.example.org")
                self.assertFalse(pub_b["library_has_password"])
                self.assertFalse(pub_b["library_has_bearer_token"])

                # Resilient to non-dict secrets.json & malformed oauth_sessions
                (Path(td) / "secrets.json").write_text("[]", encoding="utf-8")
                pub_empty = cfg.get_public_settings()
                self.assertFalse(pub_empty["providers"]["openai"]["has_key"])

                (Path(td) / "secrets.json").write_text(
                    json.dumps({"oauth_sessions": {"https://lib-b.example.org": {"expires_at": "bad"}}}),
                    encoding="utf-8",
                )
                pub_bad_sess = cfg.get_public_settings()
                self.assertFalse(pub_bad_sess["library_connected"])
            finally:
                db.close()

    def test_resolve_data_paths_and_in_memory_db_and_atomic_seeding(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gloss-a1-paths-") as td:
            # Passing --db inside a pre-existing parent directory must NOT chmod parent to 0700
            pre_dir = Path(td) / "existing_parent"
            pre_dir.mkdir(mode=0o755)
            os.chmod(pre_dir, 0o755)
            _, resolved_db, _ = resolve_data_paths(data_dir="", db_path=pre_dir / "custom.db")
            self.assertEqual(resolved_db, (pre_dir / "custom.db").resolve())
            self.assertEqual(stat.S_IMODE(os.stat(pre_dir).st_mode), 0o755)

            # In-memory Database works seamlessly across multiple calls
            mem_db = Database(":memory:")
            try:
                p = mem_db.create_paper(title="In-Memory Paper")
                self.assertEqual(mem_db.get_paper_tree(p["id"])["title"], "In-Memory Paper")
            finally:
                mem_db.close()

            # Concurrent ensure_seeded inserts exactly ONE paper (never duplicate papers)
            seed_db = Database(Path(td) / "seed.db")
            try:
                barrier = threading.Barrier(4)
                results: list[int] = []
                lock = threading.Lock()

                def do_seed() -> None:
                    barrier.wait()
                    res = ensure_seeded(seed_db)
                    with lock:
                        if res is not None:
                            results.append(res["id"])

                ts = [threading.Thread(target=do_seed) for _ in range(4)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(timeout=10.0)
                self.assertEqual(len(seed_db.list_papers()), 1)
                self.assertEqual(len(results), 1)

                # Non-string template_id raises ValidationError cleanly (not AttributeError)
                with self.assertRaises(ValidationError):
                    seed_sample_paper(seed_db, template_id=123)  # type: ignore[arg-type]
            finally:
                seed_db.close()

    def test_db_whitespace_draft_rollup_cross_paper_eval_and_split_readings(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gloss-a1-db-") as td:
            db = Database(Path(td) / "gloss.db")
            try:
                # Non-dict entries in tree skip cleanly without position gaps; whitespace title falls back
                p1 = db.create_paper_from_tree(
                    {
                        "title": "Tree Paper",
                        "sections": [
                            "ignore-me",
                            {
                                "title": "   ",
                                "job": "Sec job",
                                "paragraphs": [
                                    None,
                                    {
                                        "job": "Para job",
                                        "parts": [
                                            123,
                                            {"job": "Part 1 job", "draft_text": "\n\t  "},
                                        ],
                                    },
                                ],
                            },
                        ],
                    }
                )
                sec = p1["sections"][0]
                self.assertEqual(sec["position"], 0)
                self.assertEqual(sec["title"], "Section 1")
                para = sec["paragraphs"][0]
                self.assertEqual(para["position"], 0)
                part = para["parts"][0]
                self.assertEqual(part["position"], 0)
                self.assertEqual(part["draft_text"], "")
                # Whitespace-only draft must not count as drafted in list_papers
                self.assertEqual(db.list_papers()[0]["drafted_part_count"], 0)

                # Rollup bucket correctness for stale not_started on drafted part & partial on empty part
                rollup = compute_paragraph_job_rollup(
                    [
                        {"draft_text": "Drafted text.", "sentence_count": 1, "coach_feedback": {"job_state": "not_started"}},
                        {"draft_text": "", "sentence_count": 0, "coach_feedback": {"job_state": "partial"}},
                    ]
                )
                self.assertEqual(rollup["uncoached_parts"], 1)
                self.assertEqual(rollup["not_started_parts"], 1)
                self.assertEqual(rollup["partial_parts"], 0)

                # Cross-paper part_id rejected in record_accuracy_evaluation
                p2 = db.create_paper(title="Other Paper")
                with self.assertRaises(ValidationError):
                    db.record_accuracy_evaluation(
                        paper_id=p2["id"],
                        part_id=part["id"],
                        graded_hash="abc",
                        draft_snapshot="x",
                        job_snapshot="y",
                        provider="openai",
                        model="gpt-4.1",
                        status="green",
                        summary="ok",
                        rationale="ok",
                        citations=[],
                        quote_verifications=[],
                        trigger_source="manual",
                    )

                # Split copies matching Part-scoped reading to right_part when right_part inherits verified quote
                q_draft = 'First claim stands. Author writes "exact verbatim quotation over twenty chars" here.'
                db.update_part(part["id"], draft_text=q_draft)
                db.create_reading(
                    paper_id=p1["id"],
                    scope_type="part",
                    scope_id=part["id"],
                    doc_id="doc-alpha",
                    doc_title="Alpha Source",
                    kind="pages",
                    locator="p. 10",
                    content_text="exact verbatim quotation over twenty chars",
                )
                db.save_part_quote_verifications(
                    part["id"],
                    expected_draft_text=q_draft,
                    quote_verifications=[
                        {
                            "quote": "exact verbatim quotation over twenty chars",
                            "best_match": "exact",
                            "matched_doc_id": "doc-alpha",
                            "matched_doc_title": "Alpha Source",
                            "page": "10",
                        }
                    ],
                )
                split_res = db.split_part(part["id"], sentence_index=1)
                right_readings = [
                    r
                    for r in db.list_readings(p1["id"])
                    if r["scope_type"] == "part" and r["scope_id"] == split_res["right_part"]["id"]
                ]
                self.assertEqual(len(right_readings), 1)
                self.assertEqual(right_readings[0]["doc_id"], "doc-alpha")

                # save_paragraph_rollup clears rollup_checked_at when rollup_feedback=None and guards stale hash
                live_ctx = db.get_paragraph_context(para["id"])
                live_hash = live_ctx["current_rollup_hash"]
                saved_fresh = db.save_paragraph_rollup(
                    para["id"],
                    rollup_feedback={"overall_state": "partial", "summary": "fresh", "next_step": "n"},
                    rollup_hash=live_hash,
                )
                self.assertEqual(saved_fresh["rollup_feedback"]["summary"], "fresh")
                stale_saved = db.save_paragraph_rollup(
                    para["id"],
                    rollup_feedback={"overall_state": "satisfied", "summary": "stale-overwrite", "next_step": ""},
                    rollup_hash="outdated-hash-should-not-win",
                )
                self.assertEqual(stale_saved["rollup_feedback"]["summary"], "fresh")
                cleared = db.save_paragraph_rollup(
                    para["id"], rollup_feedback=None, rollup_hash=""
                )
                self.assertIsNone(cleared["rollup_checked_at"])
            finally:
                db.close()


class Audit0002LibraryAndReadingTests(unittest.TestCase):
    def test_verify_quote_interpretation_and_sse_jsonrpc_edge_cases(self) -> None:
        q = "Leibniz Equivalence holds across diffeomorphic models."
        # Percent similarity 89 / "89%" must be "near", NOT "exact"
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "", "parsed": {"matched": True, "similarity": 89}},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "near",
        )
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "", "parsed": {"matched": True, "similarity": "89%"}},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "near",
        )
        # {"verified": true} and {"status": "found"} -> "exact"
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "", "parsed": {"verified": True}},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "exact",
        )
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "", "parsed": {"status": "found"}},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "exact",
        )
        # {"status": "not_exact", "near": true} -> "near"
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "", "parsed": {"status": "not_exact", "near": True}},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "near",
        )
        # not_found clears page
        nf = interpret_verify_quote_result(
            quote=q,
            tool_output={"text": "", "parsed": {"found": False, "page": 12}},
            doc_id="d1",
            doc_title="D1",
        )
        self.assertEqual(nf["match_type"], "not_found")
        self.assertEqual(nf["page"], "")

        # Plain-text negation before advice does NOT misclassify as exact/near
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "No match found. Consider checking exact spelling.", "parsed": None},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "not_found",
        )
        self.assertEqual(
            interpret_verify_quote_result(
                quote=q,
                tool_output={"text": "Verdict: NOT FOUND. Try a shorter partial quote.", "parsed": None},
                doc_id="d1",
                doc_title="D1",
            )["match_type"],
            "not_found",
        )
        # "printed mid-century" does NOT parse "mid" as a printed page
        mid = interpret_verify_quote_result(
            quote=q,
            tool_output={"text": "Exact match found in printed mid-century treatise (p. 42).", "parsed": None},
            doc_id="d1",
            doc_title="D1",
        )
        self.assertEqual(mid["match_type"], "exact")
        self.assertEqual(mid["page"], "42")

        # SSE JSON-RPC ignores server-to-client ping request with same id and supports batch arrays
        sse_payload = (
            'data: {"jsonrpc":"2.0","id":7,"method":"ping"}\n\n'
            'data: [{"jsonrpc":"2.0","id":99,"result":{"ok":false}},'
            '{"jsonrpc":"2.0","id":7,"result":{"content":[{"type":"text","text":"pong"}]}}]\n\n'
        )
        matched = parse_sse_jsonrpc_response(sse_payload, expected_id=7)
        self.assertIsNotNone(matched)
        self.assertIn("result", matched)
        self.assertEqual(matched["result"]["content"][0]["text"], "pong")

    def test_oauth_blocks_cross_origin_redirect_and_preserves_refresh_on_transient_5xx(
        self,
    ) -> None:
        class RedirectingServer:
            def __init__(self) -> None:
                self._httpd: _QuietThreadingHTTPServer | None = None
                self._thread: threading.Thread | None = None
                self.base_url = ""
                self.mode = "redirect_meta"

            def __enter__(self) -> "RedirectingServer":
                ref = self

                class H(BaseHTTPRequestHandler):
                    def log_message(self, fmt: str, *args: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        if ref.mode == "redirect_meta":
                            self.send_response(302)
                            self.send_header("Location", "https://evil.example.org/steal")
                            self.end_headers()
                            return
                        if self.path == "/.well-known/oauth-authorization-server":
                            body = json.dumps(
                                {
                                    "issuer": ref.base_url,
                                    "authorization_endpoint": f"{ref.base_url}/authorize",
                                    "token_endpoint": f"{ref.base_url}/token",
                                    "registration_endpoint": f"{ref.base_url}/register",
                                }
                            ).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        self.send_response(404)
                        self.end_headers()

                    def do_POST(self) -> None:
                        ln = int(self.headers.get("Content-Length") or "0")
                        if ln:
                            self.rfile.read(ln)
                        if self.path == "/token":
                            self.send_response(503)
                            self.send_header("Content-Type", "text/plain")
                            self.end_headers()
                            self.wfile.write(b"temporarily unavailable")
                            return
                        self.send_response(404)
                        self.end_headers()

                self._httpd = _QuietThreadingHTTPServer(("127.0.0.1", 0), H)
                host, port = self._httpd.server_address[:2]
                self.base_url = f"http://{host}:{port}"
                self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
                self._thread.start()
                return self

            def __exit__(self, *args: Any) -> None:
                if self._httpd:
                    self._httpd.shutdown()
                    self._httpd.server_close()
                if self._thread:
                    self._thread.join(timeout=3.0)

        with RedirectingServer() as evil_srv, tempfile.TemporaryDirectory(prefix="gloss-a2-oauth-") as td:
            db = Database(Path(td) / "gloss.db")
            cfg = ConfigStore(db, Path(td) / "secrets.json")
            lib = LibraryMCPClient(cfg, timeout_seconds=5.0)
            try:
                cfg.update_settings({"library_url": evil_srv.base_url, "library_password": "pw"})
                with self.assertRaises(LibraryError):
                    lib.connect_and_verify()

                # Seed an expired OAuth session with refresh_token; 503 during refresh must NOT destroy refresh_token
                evil_srv.mode = "transient_503"
                cfg.update_oauth_session(
                    evil_srv.base_url,
                    {
                        "client_id": "cid-1",
                        "access_token": "old-tok",
                        "refresh_token": "keep-this-refresh-token",
                        "expires_at": time.time() - 60,
                        "token_endpoint": f"{evil_srv.base_url}/token",
                    },
                )
                with self.assertRaises(LibraryError):
                    lib.get_valid_access_token(force_refresh=True)
                sess_after = cfg.get_library_credentials()["oauth_session"]
                self.assertEqual(sess_after.get("refresh_token"), "keep-this-refresh-token")
            finally:
                db.close()

    def test_reading_service_unicode_terms_page_cover_validation_and_interleaving(self) -> None:
        # Unicode scholarly terms preserved (Gödel, Poincaré)
        eff_query, extracted_terms, conc_terms = extract_scholarly_terms(
            {
                "part": {
                    "job": "Compare Gödel and Poincaré.",
                    "draft_text": "Gödel proved incompleteness while Poincaré analyzed conventionalism in geometry.",
                },
                "paragraph": {"job": ""},
                "section": {"title": "", "job": ""},
                "paper": {"title": "", "thesis": ""},
            }
        )
        joined = f"{eff_query} {' '.join(extracted_terms)} {conc_terms}"
        self.assertIn("Gödel", joined)
        self.assertIn("Poincaré", joined)

        # _parse_library_search_hits ignores metadata lines ("Title:", "Author:", "Excerpt:")
        hits = _parse_library_search_hits(
            {
                "text": "Title: Critique of Pure Reason\nAuthor: Immanuel Kant\nExcerpt: Space is a priori.\n",
                "parsed": None,
            },
            query="Kant space",
            folder="",
            known_doc_titles={},
        )
        self.assertFalse(any(h.get("doc_id") in ("Title", "Author", "Excerpt") for h in hits))

        # _reading_covers_page avoids date range false positives (1781-1787)
        date_reading = {
            "doc_id": "kant-1781",
            "locator": "1781-1787",
            "content_text": "Historical notes on 1781-1787 edition.",
            "query_params": {},
        }
        self.assertFalse(_reading_covers_page(date_reading, "1784"))

        # Strict ReadingService input validation & pull=False preservation
        with MockLibraryServer() as mock_lib, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            srv.request_json(
                "PUT",
                "/api/settings",
                {"library_url": mock_lib.base_url, "library_password": mock_lib.password},
            )
            st, paper = srv.request_json("POST", "/api/papers", {"title": "P"})
            pid = paper["id"]

            # Explicit pull=False with empty content is respected (creates empty reading, zero MCP pulls!)
            st, r_manual = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": pid,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": False,
                    "content_text": "",
                },
            )
            self.assertEqual(st, 201)
            self.assertEqual(r_manual["content_text"], "")
            self.assertEqual(len(mock_lib.mcp_calls), 0)

            # Non-bool string "false" for pull is rejected cleanly with 400 (never coerced to True)
            st_str_pull, _ = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": pid,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": "false",
                },
            )
            self.assertEqual(st_str_pull, 400)
            self.assertEqual(len(mock_lib.mcp_calls), 0)

            # Invalid scope_id does NOT trigger MCP pull before DB scope validation
            st, _ = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "section",
                    "scope_id": 999999,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 12,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(st, 404)
            self.assertEqual(len(mock_lib.mcp_calls), 0)

            # Invalid page bounds -> 400
            st, _ = srv.request_json(
                "POST",
                f"/api/papers/{pid}/readings",
                {
                    "scope_type": "paper",
                    "scope_id": pid,
                    "doc_id": "earman-norton-1987",
                    "kind": "pages",
                    "start_page": 15,
                    "end_page": 12,
                    "pull": True,
                },
            )
            self.assertEqual(st, 400)


class Audit0003LlmCoachAccuracySchedulerTests(unittest.TestCase):
    def test_llm_security_wire_normalization_o3_and_sse_bom_cr_cancel(self) -> None:
        client = LLMClient(timeout_seconds=5.0)
        # Reject file:// base_url and CRLF in api_key
        with self.assertRaises(LLMConfigError):
            client.validate_config(
                provider="openai", model="gpt-4.1", api_key="mock-oai-cred-1234", base_url="file:///etc/passwd"
            )
        with self.assertRaises(LLMConfigError) as ctx:
            client.validate_config(
                provider="openai", model="gpt-4.1", api_key="mock-oai-cred-secret\r\nX-Evil: 1"
            )
        self.assertNotIn("mock-oai-cred-secret", str(ctx.exception))

        # Trailing /v1 normalization, o3 omits temperature, UTF-8 BOM + bare CR SSE framing + Gemini 1-item list
        with MockLLMServer() as mock_llm:
            mock_llm.responder = lambda p, m, h, b: {
                "sse_raw": (
                    b"\xef\xbb\xbf"
                    b'data: {"choices":[{"delta":{"content":"{\\"ok\\": true}"}}]}\r'
                    b"\r"
                    b"data: [DONE]\r\r"
                )
            }
            parsed = client.stream_generate_json(
                provider="openai",
                model="o3",
                api_key="mock-oai-cred-o3",
                base_url=f"{mock_llm.base_url}/v1",
                system_prompt="Return JSON.",
                user_prompt="Hi",
            )
            self.assertEqual(parsed, {"ok": True})
            req = mock_llm.requests[-1]
            self.assertEqual(req["path"], "/v1/chat/completions")
            self.assertNotIn("temperature", req["body"])

            # Gemini 1-element list frame + empty error ignored
            mock_llm.responder = lambda p, m, h, b: {
                "sse_raw": (
                    b'data: [{"candidates":[{"content":{"parts":[{"text":"{\\"g\\": 1}"}]}}],"error":""}]\n\n'
                )
            }
            g_parsed = client.stream_generate_json(
                provider="gemini",
                model="gemini-2.5-flash",
                api_key="mock-gem-cred-1234",
                base_url=f"{mock_llm.base_url}/v1beta",
                system_prompt="Return JSON.",
                user_prompt="Hi",
            )
            self.assertEqual(g_parsed, {"g": 1})

            # should_cancel checked BEFORE urlopen/dispatch
            with self.assertRaises(LLMStreamCancelled):
                client.stream_generate_json(
                    provider="openai",
                    model="gpt-4.1-mini",
                    api_key="mock-oai-cred-cancel",
                    base_url=mock_llm.base_url,
                    system_prompt="Return JSON.",
                    user_prompt="Hi",
                    should_cancel=lambda: True,
                )

    def test_coach_pre_validation_update_seq_bump_and_scheduler_settings_preservation(
        self,
    ) -> None:
        with MockLLMServer() as mock_llm, RunningGlossServer(
            enable_scheduler=False, seed_if_empty=False
        ) as srv:
            st, paper = srv.request_json("POST", "/api/papers", {"title": "Coach Paper"})
            st, sec = srv.request_json("POST", f"/api/papers/{paper['id']}/sections", {"title": "S1"})
            st, para = srv.request_json("POST", f"/api/sections/{sec['id']}/paragraphs", {"job": "P1"})
            st, pt = srv.request_json("POST", f"/api/paragraphs/{para['id']}/parts", {"job": "J1"})
            pt_id = pt["id"]

            # Coach without API key must fail 400 BEFORE mutating draft_text or coach_seq!
            st_fail, err = srv.request_json(
                "POST",
                f"/api/parts/{pt_id}/coach",
                {"draft_text": "Should not be saved!", "seq": 1},
            )
            self.assertEqual(st_fail, 400)
            self.assertEqual(err["code"], "missing_api_key")
            pt_after = srv.app.db.get_part(pt_id)
            self.assertEqual(pt_after["draft_text"], "")
            self.assertEqual(pt_after["coach_seq"], 0)

            # Non-empty PATCH changing draft_text or job supersedes in-flight coaching via stale checks
            is_stale, eff_seq, ctx = srv.app.db.prepare_coach_request(
                pt_id, draft_text="Draft v1.", seq=1
            )
            self.assertFalse(is_stale)
            st, _ = srv.request_json("PATCH", f"/api/parts/{pt_id}", {"draft_text": "Draft v2."})
            self.assertEqual(st, 200)
            self.assertTrue(
                srv.app.db.is_coach_seq_stale(
                    pt_id,
                    eff_seq,
                    had_nonempty_draft=True,
                    expected_draft_text="Draft v1.",
                    expected_job=ctx["part"]["job"],
                )
            )
            became_stale, saved_part = srv.app.db.save_coach_result(
                pt_id,
                eff_seq,
                {"job_state": "satisfied", "fulfilled": [], "what_else_to_write": [], "sentence_note": ""},
                had_nonempty_draft=True,
                expected_draft_text="Draft v1.",
                expected_job=ctx["part"]["job"],
            )
            self.assertTrue(became_stale)
            self.assertIsNone(saved_part["coach_feedback"])

            # Manual scheduler run_now fails cleanly with 400 missing_api_key when frontier unconfigured
            st, run_res = srv.request_json("POST", "/api/scheduler/run-now", {})
            self.assertEqual(st, 400)
            self.assertEqual(run_res["code"], "missing_api_key")

            # Saving unrelated settings does NOT reset scheduler's next_run_at wait timer
            sched = AccuracyScheduler(srv.app.config, srv.app.accuracy)
            sched.start()
            try:
                # Give loop a moment to compute initial next_run_at
                time.sleep(0.05)
                before_status = sched.get_status()
                self.assertIsNotNone(before_status["next_run_at"])
                sched.notify_settings_changed()
                time.sleep(0.05)
                after_status = sched.get_status()
                self.assertEqual(before_status["next_run_at"], after_status["next_run_at"])
            finally:
                sched.stop(timeout=2.0)


class Audit0005ExportOutlineMetricsServerCliTests(unittest.TestCase):
    def test_export_hyphenated_titles_locators_deferred_latex_footnotes_newlines_and_escapes(
        self,
    ) -> None:
        paper = {
            "id": 1,
            "title": "Spacetime\nOntology",
            "thesis": "Line one\n\nLine two",
            "author": "A. Scholar\nDept",
            "readings": [
                {
                    "id": 101,
                    "scope_type": "section",
                    "scope_id": 10,
                    "doc_id": "earman-1987",
                    "doc_title": "Hole Story",
                    "kind": "pages",
                    "locator": "12-12",
                    "content_text": "Leibniz Equivalence excerpt.",
                },
                {
                    "id": 102,
                    "scope_type": "section",
                    "scope_id": 11,
                    "doc_id": "maudlin-1988",
                    "doc_title": "Essence of Space-Time",
                    "kind": "pages",
                    "locator": "5",
                    "content_text": "Metric essentialism.",
                },
            ],
            "sections": [
                {
                    "id": 10,
                    "title": "4-Dimensional Eternalism",
                    "job": "Defend 4Dism.",
                    "paragraphs": [
                        {
                            "id": 20,
                            "job": "State claim.",
                            "parts": [
                                {
                                    "id": 30,
                                    "job": "Quote Earman.",
                                    "draft_text": 'Use `code` and minus \u22121 with "Leibniz Equivalence excerpt." here.',
                                    "accuracy_status": "green",
                                    "quote_verifications": [
                                        {
                                            "quote": "Leibniz Equivalence excerpt.",
                                            "best_match": "exact",
                                            "matched_doc_id": "earman-1987",
                                            "matched_doc_title": "Hole Story",
                                            "page": "printed 12\u201312",
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                },
                {
                    "id": 11,
                    "title": "3-Sphere Topology",
                    "job": "Empty section with reading.",
                    "paragraphs": [],
                },
                {
                    "id": 12,
                    "title": "1987-1989 Hole Debate",
                    "job": "Survey debate.",
                    "paragraphs": [],
                },
            ],
        }

        md = render_paper_markdown(paper, include_placeholders=True, include_footnotes=True, mode="clean")
        self.assertIn("# Spacetime Ontology", md)
        self.assertIn("## 4-Dimensional Eternalism", md)
        self.assertIn("## 3-Sphere Topology", md)
        self.assertIn("## 1987-1989 Hole Debate", md)
        # 12-12 normalized to p. 12 and deduplicated with printed 12–12; empty section reading preserved
        self.assertIn("p. 12", md)
        self.assertNotIn("pp. 12-12", md)
        self.assertIn("Essence of Space-Time", md)

        tex = render_paper_latex(paper, include_placeholders=True, include_footnotes=True, mode="annotated")
        self.assertIn(r"\section{4-Dimensional Eternalism}", tex)
        self.assertIn(r"\section{3-Sphere Topology}", tex)
        self.assertIn(r"\section{1987-1989 Hole Debate}", tex)
        # Deferred LaTeX footnote resolution upgrades section reading with child '(verified exact quote)'
        self.assertIn("(verified exact quote)", tex)
        # Backtick & Unicode minus U+2212 safely escaped for pdflatex
        self.assertIn(r"\textasciigrave{}", tex)
        self.assertIn(r"\ensuremath{-}", tex)
        self.assertNotIn("\u2212", tex)

    def test_outline_io_bullets_indent0_subsections_regexes_and_metadata_preservation(self) -> None:
        # 1. Markdown `- Job:` bullet under `## Section` is NOT swallowed as section["job"]
        md_outline = (
            "# Paper Title\n\n"
            "## Section One\n"
            "- Job: Explain manifold substantivalism.\n"
            "- Job: Contrast with relationism.\n"
        )
        parsed = parse_outline(md_outline)
        self.assertEqual(parsed["sections"][0]["job"], "")
        parts = parsed["sections"][0]["paragraphs"][0]["parts"]
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0]["job"], "Explain manifold substantivalism.")

        # 2. Indent-0 subsections nest cleanly under indent-0 numbered section
        raw_indent0 = (
            "1. Intro\n"
            "1.1 Background on substantivalism\n"
            "1.2 Main thesis statement\n"
        )
        res0 = parse_raw_outline_deterministic(raw_indent0)
        self.assertEqual(len(res0["sections"]), 1)
        self.assertEqual(len(res0["sections"][0]["paragraphs"]), 2)

        raw_alpha0 = "1. Core Argument\nA. First premise\nB. Second premise\n"
        res_a0 = parse_raw_outline_deterministic(raw_alpha0)
        self.assertEqual(len(res_a0["sections"]), 1)
        self.assertEqual(len(res_a0["sections"][0]["paragraphs"]), 2)

        # 3. Prose starting with 'Paragraph-level...', 'p. 518 ...', 'Section did not...' is NOT corrupted
        prose = (
            "## Analysis\n"
            "Paragraph-level coherence matters for metaphysics.\n"
            "p. 518 introduces Leibniz Equivalence.\n"
            "Section did not require a separate heading here.\n"
        )
        res_prose = parse_raw_outline_deterministic(prose)
        self.assertEqual(len(res_prose["sections"]), 1)
        all_text = json.dumps(res_prose)
        self.assertIn("Paragraph-level coherence", all_text)
        self.assertIn("p. 518 introduces", all_text)
        self.assertIn("Section did not require", all_text)

        # 4. Metadata Draft:/Example: preserved even with continuation prose
        meta_raw = (
            "## Core\n"
            "- Outline claim\n"
            "  Draft: Preserved draft sentence.\n"
            "  Example: Preserved example sentence.\n"
            "  Additional explanatory note.\n"
        )
        res_meta = parse_raw_outline_deterministic(meta_raw)
        all_parts = [
            pt
            for s in res_meta["sections"]
            for p in s["paragraphs"]
            for pt in p["parts"]
        ]
        self.assertTrue(any("Preserved draft sentence." in pt["draft_text"] for pt in all_parts))
        self.assertTrue(any("Preserved example sentence." in pt["example_text"] for pt in all_parts))

    def test_text_metrics_unicode_superscripts_rule5_and_rule9(self) -> None:
        # Unicode accented initials, non-Latin words, and ASCII-only digit check (superscripts)
        self.assertEqual(count_academic_sentences("É. Cartan developed torsion geometry."), 1)
        self.assertEqual(count_academic_sentences("St. Étienne wrote widely."), 1)
        self.assertEqual(count_academic_sentences("οὐσία."), 1)
        self.assertEqual(count_academic_sentences("Spacetime is curved.² Einstein agreed."), 2)
        # Rule 9 closing trailer must NOT falsely merge
        self.assertEqual(count_academic_sentences("(See M.) Maudlin disagrees."), 2)
        self.assertEqual(
            count_academic_sentences('He named the region "A." W. V. O. Quine disagreed.'), 2
        )
        # Rule 5 'App. A.' stays intact as one sentence; followed by 'However' splits into two
        self.assertEqual(split_academic_sentences("See App. A."), ["See App. A."])
        self.assertEqual(
            split_academic_sentences("See App. A. However, the proof omits torsion."),
            ["See App. A.", "However, the proof omits torsion."],
        )

    def test_server_csrf_host_405_head_413_overflow_cache_control_and_cli_guards(self) -> None:
        with RunningGlossServer(enable_scheduler=False, seed_if_empty=True) as srv:
            host_port = urllib.parse.urlsplit(srv.base_url).netloc
            host, port_s = host_port.split(":")
            port = int(port_s)

            # 1. Cross-origin Origin on POST -> 403 CSRF
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/papers",
                    body=json.dumps({"title": "CSRF"}),
                    headers={
                        "Host": host_port,
                        "Origin": "https://evil.example.org",
                        "Content-Type": "application/json",
                    },
                )
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 403)
            finally:
                conn.close()

            # 2. Content-Type: text/plain on mutating JSON route -> 415
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/papers",
                    body='{"title":"Plain"}',
                    headers={"Host": host_port, "Content-Type": "text/plain"},
                )
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 415)
            finally:
                conn.close()

            # 3. Rebound Host header -> 403
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request("GET", "/api/health", headers={"Host": "rebound.evil.example:8765"})
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 403)
            finally:
                conn.close()

            # 4. Wrong HTTP method -> 405 method_not_allowed; HEAD -> 200 empty body
            st_405, err_405 = srv.request_json("DELETE", "/api/health")
            self.assertEqual(st_405, 405)
            self.assertEqual(err_405["code"], "method_not_allowed")

            st_head, _, head_body = srv.request("HEAD", "/api/health")
            self.assertEqual(st_head, 200)
            self.assertEqual(head_body, b"")

            # 5. Oversized JSON payload (Content-Length > MAX_JSON_BODY_BYTES) -> 413
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.putrequest("POST", "/api/papers")
                conn.putheader("Host", host_port)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(MAX_JSON_BODY_BYTES + 1))
                conn.endheaders()
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 413)
            finally:
                conn.close()

            # 6. Integer > 2^63-1 -> 400 (never 500 OverflowError); null int field -> 400
            st_ov, _ = srv.request_json("GET", "/api/papers/999999999999999999999999")
            self.assertEqual(st_ov, 400)
            st_null, _ = srv.request_json("POST", "/api/library/search", {"query": "x", "limit": None})
            self.assertEqual(st_null, 400)

            # 7. Export carries Cache-Control: no-store
            st_p, papers_resp = srv.request_json("GET", "/api/papers")
            self.assertEqual(st_p, 200)
            pid = papers_resp["papers"][0]["id"]
            st_exp, hdrs_exp, _ = srv.request("GET", f"/api/papers/{pid}/export?format=markdown")
            self.assertEqual(st_exp, 200)
            self.assertIn("no-store", hdrs_exp.get("cache-control", ""))

            # 8. Secret redaction across /api/library/search proxy error responses
            raw_bearer = "secret-bearer-token-leak-test-9999"
            srv.request_json(
                "PUT",
                "/api/settings",
                {
                    "library_url": "http://127.0.0.1:1",
                    "library_bearer_token": raw_bearer,
                },
            )
            st_lib_err, lib_err = srv.request_json("POST", "/api/library/search", {"query": "hole"})
            self.assertGreaterEqual(st_lib_err, 400)
            self.assertNotIn(raw_bearer, json.dumps(lib_err))

        # 8. CLI rejects out-of-range --port cleanly without starting server
        with tempfile.TemporaryDirectory(prefix="gloss-a5-cli-") as td:
            proc = subprocess.run(
                [sys.executable, "-m", "gloss", "--port", "70000", "--data-dir", td],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--port", proc.stderr)


if __name__ == "__main__":
    unittest.main()
