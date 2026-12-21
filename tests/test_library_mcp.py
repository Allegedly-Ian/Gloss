"""End-to-end tests for PDF Library OAuth 2.1 + PKCE, token rotation, and Streamable HTTP `/mcp`."""

from __future__ import annotations

import tempfile
import time
import unittest

from gloss.config import ConfigStore, normalize_library_url, resolve_data_paths
from gloss.db import Database
from gloss.library_mcp import (
    LibraryAuthError,
    LibraryConfigError,
    LibraryMCPClient,
    LibraryMCPError,
    LibraryToolError,
    interpret_verify_quote_result,
    parse_sse_jsonrpc_response,
)
from tests.helpers import MockLibraryServer


class LibraryMCPClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gloss-lib-test-")
        _, db_path, secrets_path = resolve_data_paths(data_dir=self._tmp.name)
        self.db = Database(db_path)
        self.config = ConfigStore(self.db, secrets_path)
        self.client = LibraryMCPClient(self.config, timeout_seconds=10.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_normalize_library_url_strips_trailing_slashes_and_mcp(self) -> None:
        self.assertEqual(
            normalize_library_url("https://library.example.com/mcp/"),
            "https://library.example.com",
        )
        self.assertEqual(
            normalize_library_url("  http://127.0.0.1:9100/  "),
            "http://127.0.0.1:9100",
        )

    def test_full_oauth21_pkce_flow_all_six_tools_json_and_sse_and_session_expiry(self) -> None:
        with MockLibraryServer(password="correct-horse-battery") as srv:
            self.config.update_settings(
                {
                    "library_url": f"{srv.base_url}/mcp/",
                    "library_password": "correct-horse-battery",
                }
            )

            # 1. list_documents over application/json triggers discovery + registration + PKCE + MCP init
            docs = self.client.list_documents(query="Earman")
            self.assertIn("earman-norton-1987", docs["text"])
            self.assertEqual(len(srv.register_calls), 1)
            self.assertEqual(len(srv.authorize_calls), 1)
            self.assertEqual(len(srv.login_calls), 1)
            self.assertEqual(len(srv.token_calls), 1)

            # 2. Switch server to multi-event SSE (`text/event-stream`) and exercise remaining 5 tools
            srv.response_mode = "sse"

            info = self.client.document_info("earman-norton-1987")
            self.assertIn("What Price Spacetime Substantivalism?", info["text"])

            pages = self.client.read_pages("earman-norton-1987", start_page=12, end_page=13)
            self.assertIn("--- page 12 (printed 518) ---", pages["text"])
            self.assertIn("--- page 13 (printed 524) ---", pages["text"])

            conc = self.client.concordance("earman-norton-1987", terms="Leibniz Equivalence")
            self.assertIn("Diffeomorphic models", conc["text"])

            search_res = self.client.search("substantivalism", doc_id="earman-norton-1987")
            self.assertIn("Search hits", search_res["text"])

            vq = self.client.verify_quote(
                "earman-norton-1987",
                "Diffeomorphic models represent the same physical situation.",
            )
            self.assertEqual(vq["parsed"]["status"], "exact")

            # Cached tokens reused: still only 1 registration and 1 login
            self.assertEqual(len(srv.register_calls), 1)
            self.assertEqual(len(srv.login_calls), 1)

            # 3. Expire MCP session on server -> client transparently re-initializes on 404
            srv.expire_mcp_sessions()
            after_expiry = self.client.document_info("maudlin-1988")
            self.assertIn("Tim Maudlin", after_expiry["text"])

            # 4. MCP tool `isError: true` surfaces LibraryToolError
            srv.force_tool_is_error = True
            with self.assertRaises(LibraryToolError):
                self.client.list_documents()

    def test_login_401_wrong_password_429_throttled_and_state_mismatch(self) -> None:
        with MockLibraryServer(password="expected-pw") as srv:
            # Wrong password -> HTTP 401
            self.config.update_settings(
                {"library_url": srv.base_url, "library_password": "wrong-pw"}
            )
            with self.assertRaises(LibraryAuthError) as ctx_401:
                self.client.list_documents()
            self.assertEqual(ctx_401.exception.status_code, 401)

            # Rate-limited -> HTTP 429
            self.config.update_settings({"library_password": "expected-pw"})
            srv.throttled = True
            with self.assertRaises(LibraryAuthError) as ctx_429:
                self.client.list_documents()
            self.assertEqual(ctx_429.exception.status_code, 429)
            srv.throttled = False

            # Tampered OAuth state parameter -> rejected
            srv.tamper_state = True
            with self.assertRaises(LibraryAuthError) as ctx_state:
                self.client.list_documents()
            self.assertIn("state", str(ctx_state.exception).lower())

    def test_proactive_and_reactive_refresh_rotation_and_reauth_fallback(self) -> None:
        with MockLibraryServer(password="rotate-pw") as srv:
            srv.token_ttl_seconds = 0.35
            self.config.update_settings(
                {"library_url": srv.base_url, "library_password": "rotate-pw"}
            )

            self.client.list_documents()
            creds_1 = self.config.get_library_credentials()["oauth_session"]
            first_at = creds_1["access_token"]
            first_rt = creds_1["refresh_token"]

            # Wait past TTL so proactive expiry check rotates both access_token and refresh_token
            time.sleep(0.45)
            srv.token_ttl_seconds = 3600.0
            self.client.list_documents()
            creds_2 = self.config.get_library_credentials()["oauth_session"]
            self.assertNotEqual(creds_2["access_token"], first_at)
            self.assertNotEqual(creds_2["refresh_token"], first_rt)
            self.assertTrue(creds_2["access_token"].startswith("at-rot-"))
            self.assertTrue(creds_2["refresh_token"].startswith("rt-rot-"))

            # Reactive 401 from /mcp triggers another refresh rotation
            srv.invalidate_access_tokens()
            self.client.list_documents()
            creds_3 = self.config.get_library_credentials()["oauth_session"]
            self.assertNotEqual(creds_3["access_token"], creds_2["access_token"])
            self.assertNotEqual(creds_3["refresh_token"], creds_2["refresh_token"])

            # If refresh token itself fails, client transparently re-authenticates via PKCE password login
            # while reusing the cached dynamic client_id!
            srv.fail_refresh = True
            srv.invalidate_access_tokens()
            docs = self.client.list_documents()
            self.assertIn("maudlin-1988", docs["text"])
            self.assertEqual(len(srv.register_calls), 1)
            self.assertEqual(len(srv.login_calls), 2)

    def test_direct_bearer_token_override_skips_oauth_flow(self) -> None:
        with MockLibraryServer() as srv:
            self.config.update_settings(
                {
                    "library_url": srv.base_url,
                    "library_bearer_token": "direct-override-token-xyz",
                }
            )
            docs = self.client.list_documents()
            self.assertIn("earman-norton-1987", docs["text"])
            self.assertEqual(len(srv.register_calls), 0)
            self.assertEqual(len(srv.login_calls), 0)

    def test_multiline_sse_jsonrpc_parsing_matches_target_id(self) -> None:
        sse_stream = (
            ": heartbeat\r\n"
            "event: message\r\n"
            'data: {"jsonrpc": "2.0", "id": 99, "result": {"wrong": true}}\r\n\r\n'
            "event: message\r\n"
            'data: {\r\n'
            'data:   "jsonrpc": "2.0",\r\n'
            'data:   "id": 7,\r\n'
            'data:   "result": {"content": [{"type": "text", "text": "Multiline SSE OK"}]}\r\n'
            "data: }\r\n\r\n"
        )
        matched = parse_sse_jsonrpc_response(sse_stream, expected_id=7)
        self.assertEqual(matched["id"], 7)
        self.assertEqual(matched["result"]["content"][0]["text"], "Multiline SSE OK")

    def test_updating_or_clearing_library_password_invalidates_cached_oauth_tokens(self) -> None:
        with MockLibraryServer(password="initial-good-pw") as srv:
            self.config.update_settings(
                {
                    "library_url": srv.base_url,
                    "library_password": "initial-good-pw",
                }
            )
            docs = self.client.list_documents()
            self.assertIn("earman-norton-1987", docs["text"])
            self.assertTrue(self.config.get_public_settings()["library_connected"])
            sess_before = self.config.get_library_credentials()["oauth_session"]
            cached_client_id = sess_before["client_id"]
            self.assertTrue(bool(sess_before.get("access_token")))
            self.assertTrue(bool(sess_before.get("refresh_token")))

            # Changing password to an invalid one must invalidate cached tokens immediately
            pub_bad = self.config.update_settings({"library_password": "wrong-new-pw"})
            self.assertFalse(pub_bad["library_connected"])
            sess_after_change = self.config.get_library_credentials()["oauth_session"]
            self.assertEqual(sess_after_change.get("client_id"), cached_client_id)
            self.assertIsNone(sess_after_change.get("access_token"))
            self.assertIsNone(sess_after_change.get("refresh_token"))

            with self.assertRaises(LibraryAuthError) as ctx_bad:
                self.client.list_documents()
            self.assertEqual(ctx_bad.exception.status_code, 401)
            # Subsequent request still fails rather than falling back to prior tokens
            with self.assertRaises(LibraryAuthError):
                self.client.connect_and_verify(force_reauth=False)

            # Fixing password re-authenticates cleanly while reusing cached dynamic client_id
            self.config.update_settings({"library_password": "initial-good-pw"})
            self.client.list_documents()
            self.assertTrue(self.config.get_public_settings()["library_connected"])
            self.assertEqual(len(srv.register_calls), 1)

            # Clearing password to "" disconnects and purges cached OAuth tokens
            pub_cleared = self.config.update_settings({"library_password": ""})
            self.assertFalse(pub_cleared["library_has_password"])
            self.assertFalse(pub_cleared["library_connected"])
            self.assertFalse(pub_cleared["library_configured"])
            with self.assertRaises(LibraryConfigError):
                self.client.list_documents()

    def test_interpret_verify_quote_result_handles_null_and_string_similarity(self) -> None:
        null_sim = interpret_verify_quote_result(
            quote="Diffeomorphic models represent the same physical situation.",
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            tool_output={
                "text": '{"found": true, "similarity": null, "printed_page": "518"}',
                "parsed": {"found": True, "similarity": None, "printed_page": "518"},
            },
        )
        self.assertEqual(null_sim["match_type"], "exact")
        self.assertEqual(null_sim["page"], "518")

        near_sim = interpret_verify_quote_result(
            quote="Diffeomorphic models represent a similar physical situation.",
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            tool_output={
                "text": '{"matched": true, "similarity": 0.88, "page": 12}',
                "parsed": {"matched": True, "similarity": 0.88, "page": 12},
            },
        )
        self.assertEqual(near_sim["match_type"], "near")
        self.assertEqual(near_sim["page"], "12")

    def test_plain_text_verify_quote_does_not_misclassify_echoed_keywords_and_parses_pages(
        self,
    ) -> None:
        # Exact match whose echoed quote contains "Approximate"
        exact_with_approx = interpret_verify_quote_result(
            quote="Approximate metric matching suffices to underwrite everyday modal discourse.",
            doc_id="maudlin-1988",
            doc_title="Maudlin (1988)",
            tool_output={
                "text": (
                    'EXACT MATCH (printed p. 86): '
                    '"Approximate metric matching suffices to underwrite everyday modal discourse."'
                ),
                "parsed": None,
            },
        )
        self.assertEqual(exact_with_approx["match_type"], "exact")
        self.assertEqual(exact_with_approx["page"], "86")

        # Exact match whose echoed quote contains "no match", "partial", and "not found"
        exact_with_negations = interpret_verify_quote_result(
            quote="There is no match or partial overlap — not found in flat space.",
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            tool_output={
                "text": (
                    "EXACT MATCH on page 12 (printed 518): "
                    '"There is no match or partial overlap — not found in flat space."'
                ),
                "parsed": None,
            },
        )
        self.assertEqual(exact_with_negations["match_type"], "exact")
        self.assertEqual(exact_with_negations["page"], "518")

        # Multi-line unquoted passage echoing "Approximate" and "no match"
        multiline_exact = interpret_verify_quote_result(
            quote="Approximate metric matching suffices; no match is needed for haecceities.",
            doc_id="maudlin-1988",
            doc_title="Maudlin (1988)",
            tool_output={
                "text": (
                    "Verdict: Exact match\n"
                    "Printed page: 86 (PDF page 5)\n"
                    "Passage: Approximate metric matching suffices; no match is needed for haecceities."
                ),
                "parsed": None,
            },
        )
        self.assertEqual(multiline_exact["match_type"], "exact")
        self.assertEqual(multiline_exact["page"], "86")

        # Converse: NOT FOUND and NEAR MATCH whose echoed quote contains "exact match" / "verified"
        not_found_with_exact_words = interpret_verify_quote_result(
            quote="An exact match between models is verified by observation.",
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            tool_output={
                "text": (
                    'NOT FOUND in earman-norton-1987: '
                    '"An exact match between models is verified by observation."'
                ),
                "parsed": None,
            },
        )
        self.assertEqual(not_found_with_exact_words["match_type"], "not_found")
        self.assertEqual(not_found_with_exact_words["page"], "")

        near_with_exact_words = interpret_verify_quote_result(
            quote="Diffeomorphic models represent the exact physical situation.",
            doc_id="earman-norton-1987",
            doc_title="Earman & Norton (1987)",
            tool_output={
                "text": (
                    'NEAR MATCH (89% similarity, PDF p. 12): '
                    '"Diffeomorphic models represent the exact physical situation."'
                ),
                "parsed": None,
            },
        )
        self.assertEqual(near_with_exact_words["match_type"], "near")
        self.assertEqual(near_with_exact_words["page"], "12")

    def test_plain_text_verify_quote_negated_exact_and_compound_near_phrasings(self) -> None:
        negated_not_found_cases = [
            "No exact match found in doc-1.",
            "No exact match was found in doc-1.",
            "Quote not verified in doc-1.",
            "Quote could not be verified verbatim in doc-1.",
            "Exact match not found in doc-1.",
            "No exact or near match found in doc-1.",
            "None found in doc-1.",
            "Verdict: No exact match\nPassage: Approximate metric matching suffices.",
        ]
        for raw_text in negated_not_found_cases:
            with self.subTest(raw_text=raw_text):
                res = interpret_verify_quote_result(
                    quote="Diffeomorphic models represent the same physical situation.",
                    doc_id="doc-1",
                    doc_title="Earman & Norton (1987)",
                    tool_output={"text": raw_text, "parsed": None},
                )
                self.assertEqual(res["match_type"], "not_found")
                self.assertEqual(res["page"], "")

        compound_near_cases = [
            ("No exact match; near match (89%) on printed p. 518.", "518"),
            ("Not an exact match; approximate match on p. 12.", "12"),
            ("Verdict: No exact match \u2014 near match on printed p. 86", "86"),
            (
                "No exact match.\nNear match (89% similarity) on printed p. 518.\n"
                "Passage: Diffeomorphic models represent a similar physical situation.",
                "518",
            ),
            ("Exact match not found; closest match (91%) on p. 14.", "14"),
            ("No exact match on p. 10; approximate match on p. 12.", "12"),
        ]
        for raw_text, expected_page in compound_near_cases:
            with self.subTest(raw_text=raw_text):
                res = interpret_verify_quote_result(
                    quote="Diffeomorphic models represent the same physical situation.",
                    doc_id="doc-1",
                    doc_title="Earman & Norton (1987)",
                    tool_output={"text": raw_text, "parsed": None},
                )
                self.assertEqual(res["match_type"], "near")
                self.assertEqual(res["page"], expected_page)

    def test_library_mcp_errors_redact_all_stored_secrets(self) -> None:
        lib_pw = "lib-secret-pw-4242"
        api_key = "sk-gemini-secret-4242"
        static_tok = "direct-override-token-xyz"

        with MockLibraryServer(password=lib_pw) as srv:
            self.config.update_settings(
                {
                    "api_keys": {"gemini": api_key},
                    "library_url": srv.base_url,
                    "library_password": lib_pw,
                }
            )
            # Establish OAuth session so access_token and refresh_token are also stored in secrets.json
            self.client.list_documents()
            oauth_sess = self.config.get_library_credentials()["oauth_session"]
            access_tok = oauth_sess["access_token"]
            refresh_tok = oauth_sess["refresh_token"]

            # 1. JSON-RPC error scrubbing across all stored secrets
            rpc_err_body = (
                f'{{"jsonrpc":"2.0","id":1,"error":{{"code":-32000,'
                f'"message":"Leaked {lib_pw} {api_key} {access_tok} {refresh_tok}"}}}}'
            ).encode("utf-8")
            with self.assertRaises(LibraryMCPError) as rpc_ctx:
                self.client._decode_mcp_rpc_body("application/json", rpc_err_body, 1, extra_secret=static_tok)
            rpc_msg = str(rpc_ctx.exception)
            for secret in (lib_pw, api_key, access_tok, refresh_tok):
                self.assertNotIn(secret, rpc_msg)
            self.assertIn("[REDACTED]", rpc_msg)

            # 2. Live HTTP MCP `isError: true` response body echoing secrets
            orig_post = self.client._send_mcp_post_unlocked

            def leaky_tool_error_post(**kwargs: object) -> tuple[int, dict[str, str], bytes]:
                payload = kwargs["payload"]
                assert isinstance(payload, dict)
                req_id = payload.get("id")
                body = (
                    f'{{"jsonrpc":"2.0","id":{req_id},"result":{{'
                    f'"isError":true,"content":[{{"type":"text","text":"Failed with {lib_pw} and {api_key} and {access_tok}"}}]}}}}'
                ).encode("utf-8")
                return 200, {"content-type": "application/json"}, body

            self.client._send_mcp_post_unlocked = leaky_tool_error_post  # type: ignore[method-assign]
            try:
                with self.assertRaises(LibraryToolError) as tool_ctx:
                    self.client.concordance("earman-norton-1987", "hole")
            finally:
                self.client._send_mcp_post_unlocked = orig_post  # type: ignore[method-assign]
            tool_msg = str(tool_ctx.exception)
            for secret in (lib_pw, api_key, access_tok):
                self.assertNotIn(secret, tool_msg)
            self.assertIn("[REDACTED]", tool_msg)

            # 3. Live HTTP 500 body echoing library_password and LLM api_key (not just access_token)
            def leaky_http500_post(**kwargs: object) -> tuple[int, dict[str, str], bytes]:
                return 500, {"content-type": "text/plain"}, f"Server dump {lib_pw} {api_key} {access_tok}".encode("utf-8")

            self.client._send_mcp_post_unlocked = leaky_http500_post  # type: ignore[method-assign]
            try:
                with self.assertRaises(LibraryMCPError) as http_ctx:
                    self.client.search("hole")
            finally:
                self.client._send_mcp_post_unlocked = orig_post  # type: ignore[method-assign]
            http_msg = str(http_ctx.exception)
            for secret in (lib_pw, api_key, access_tok):
                self.assertNotIn(secret, http_msg)
            self.assertIn("[REDACTED]", http_msg)


if __name__ == "__main__":
    unittest.main()
