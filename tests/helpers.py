"""In-process ThreadingHTTPServer mocks for PDF Library OAuth2+MCP, LLM providers, and Gloss."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from gloss.server import AppContext, GlossHTTPServer


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockLibraryServer:
    """Real HTTP mock of `Allegedly-Ian/Library` OAuth 2.1 + PKCE + Streamable HTTP `/mcp`."""

    def __init__(self, password: str = "scholarly-secret-pw") -> None:
        self.password = password
        self.static_bearer_tokens: set[str] = {"direct-override-token-xyz"}
        self.token_ttl_seconds: float = 3600.0
        self.throttled: bool = False
        self.tamper_state: bool = False
        self.fail_refresh: bool = False
        self.response_mode: str = "json"  # "json" | "sse"
        self.force_tool_is_error: bool = False
        self.fail_concordance_docs: set[str] = set()
        self.tool_hook: Callable[[str, dict[str, Any]], str | None] | None = None

        self.lock = threading.RLock()
        self.register_calls: list[dict[str, Any]] = []
        self.authorize_calls: list[dict[str, Any]] = []
        self.login_calls: list[dict[str, Any]] = []
        self.token_calls: list[dict[str, Any]] = []
        self.mcp_calls: list[dict[str, Any]] = []

        self.registered_clients: set[str] = set()
        self.pending_txns: dict[str, dict[str, str]] = {}
        self.auth_codes: dict[str, dict[str, str]] = {}
        self.valid_access_tokens: set[str] = set()
        self.refresh_to_client: dict[str, str] = {}
        self.valid_mcp_sessions: set[str] = set()
        self.initialized_sessions: set[str] = set()

        self.page_revision: int = 1
        self.documents: dict[str, dict[str, Any]] = {
            "earman-norton-1987": {
                "title": "What Price Spacetime Substantivalism? The Hole Story",
                "author": "John Earman and John Norton",
                "pages": 16,
                "text_by_page": {
                    12: (
                        "--- page 12 (printed 518) ---\n"
                        "Leibniz Equivalence: Diffeomorphic models represent the same physical situation. "
                        "Manifold substantivalism must deny Leibniz Equivalence because hole diffeomorphisms "
                        "assign distinct metric fields to the very same spacetime points."
                    ),
                    13: (
                        "--- page 13 (printed 524) ---\n"
                        "Determinism may fail, but if it fails it should fail for a reason of physics "
                        "that rests on empirical evidence rather than a priori substantivalist metaphysics."
                    ),
                },
            },
            "maudlin-1988": {
                "title": "The Essence of Space-Time",
                "author": "Tim Maudlin",
                "pages": 18,
                "text_by_page": {
                    5: (
                        "--- page 5 (printed 86) ---\n"
                        "According to metric essentialism, spacetime points bear their spatiotemporal "
                        "metric relations essentially rather than accidentally."
                    ),
                },
            },
        }

        self._httpd: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "MockLibraryServer":
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send_json(
                self,
                status: int,
                data: Any,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/.well-known/oauth-authorization-server":
                    self._send_json(
                        200,
                        {
                            "issuer": server_ref.base_url,
                            "registration_endpoint": f"{server_ref.base_url}/register",
                            "authorization_endpoint": f"{server_ref.base_url}/authorize",
                            "token_endpoint": f"{server_ref.base_url}/token",
                            "code_challenge_methods_supported": ["S256"],
                        },
                    )
                    return

                if parsed.path == "/authorize":
                    qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                    with server_ref.lock:
                        server_ref.authorize_calls.append(qs)
                        cid = qs.get("client_id", "")
                        if cid not in server_ref.registered_clients:
                            self._send_json(400, {"error": "invalid_client"})
                            return
                        if qs.get("code_challenge_method") != "S256" or not qs.get("code_challenge"):
                            self._send_json(400, {"error": "invalid_pkce"})
                            return
                        if qs.get("resource") != f"{server_ref.base_url}/mcp":
                            self._send_json(400, {"error": "invalid_target"})
                            return
                        txn = f"txn-{secrets.token_hex(8)}"
                        sid = f"sid-{secrets.token_hex(8)}"
                        server_ref.pending_txns[txn] = {**qs, "cookie_sid": sid}

                    self.send_response(302)
                    self.send_header("Set-Cookie", f"lib_oauth_sid={sid}; HttpOnly; Path=/")
                    self.send_header("Location", f"{server_ref.base_url}/login?txn={txn}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""

                if parsed.path == "/register":
                    payload = json.loads(raw_body.decode("utf-8"))
                    with server_ref.lock:
                        server_ref.register_calls.append(payload)
                        client_id = f"gloss-reg-{len(server_ref.register_calls)}"
                        server_ref.registered_clients.add(client_id)
                    self._send_json(201, {"client_id": client_id, "client_name": payload.get("client_name")})
                    return

                if parsed.path == "/login":
                    form = {
                        k: v[0]
                        for k, v in urllib.parse.parse_qs(raw_body.decode("utf-8")).items()
                    }
                    cookie_hdr = self.headers.get("Cookie") or ""
                    with server_ref.lock:
                        server_ref.login_calls.append({"form": form, "cookie": cookie_hdr})
                        if server_ref.throttled:
                            self._send_json(429, {"error": "too_many_requests"})
                            return
                        txn_data = server_ref.pending_txns.get(form.get("txn", ""))
                        if not txn_data:
                            self._send_json(400, {"error": "invalid_txn"})
                            return
                        expected_cookie = f"lib_oauth_sid={txn_data['cookie_sid']}"
                        if expected_cookie not in cookie_hdr:
                            self._send_json(400, {"error": "missing_session_cookie"})
                            return
                        if form.get("password") != server_ref.password:
                            self._send_json(401, {"error": "invalid_password"})
                            return
                        server_ref.pending_txns.pop(form["txn"], None)
                        code = f"code-{secrets.token_hex(10)}"
                        server_ref.auth_codes[code] = txn_data
                        out_state = "tampered-state" if server_ref.tamper_state else txn_data["state"]
                        redirect_uri = txn_data["redirect_uri"]

                    loc = f"{redirect_uri}?{urllib.parse.urlencode({'code': code, 'state': out_state})}"
                    self.send_response(302)
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if parsed.path == "/token":
                    form = {
                        k: v[0]
                        for k, v in urllib.parse.parse_qs(raw_body.decode("utf-8")).items()
                    }
                    with server_ref.lock:
                        server_ref.token_calls.append(form)
                        grant_type = form.get("grant_type")
                        if grant_type == "authorization_code":
                            code = form.get("code", "")
                            code_info = server_ref.auth_codes.pop(code, None)
                            if not code_info:
                                self._send_json(400, {"error": "invalid_grant"})
                                return
                            verifier = form.get("code_verifier", "")
                            computed_challenge = (
                                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                                .decode("ascii")
                                .rstrip("=")
                            )
                            if (
                                computed_challenge != code_info["code_challenge"]
                                or form.get("client_id") != code_info["client_id"]
                                or form.get("redirect_uri") != code_info["redirect_uri"]
                                or form.get("resource") != f"{server_ref.base_url}/mcp"
                            ):
                                self._send_json(400, {"error": "pkce_or_param_mismatch"})
                                return

                            access_tok = f"at-{secrets.token_hex(10)}"
                            refresh_tok = f"rt-{secrets.token_hex(10)}"
                            server_ref.valid_access_tokens.add(access_tok)
                            server_ref.refresh_to_client[refresh_tok] = code_info["client_id"]
                            self._send_json(
                                200,
                                {
                                    "access_token": access_tok,
                                    "refresh_token": refresh_tok,
                                    "expires_in": server_ref.token_ttl_seconds,
                                    "token_type": "Bearer",
                                },
                            )
                            return

                        if grant_type == "refresh_token":
                            if server_ref.fail_refresh:
                                self._send_json(400, {"error": "invalid_grant"})
                                return
                            rt = form.get("refresh_token", "")
                            owner_cid = server_ref.refresh_to_client.pop(rt, None)
                            if not owner_cid or owner_cid != form.get("client_id"):
                                self._send_json(400, {"error": "invalid_refresh_token"})
                                return
                            new_access = f"at-rot-{secrets.token_hex(10)}"
                            new_refresh = f"rt-rot-{secrets.token_hex(10)}"
                            server_ref.valid_access_tokens.clear()
                            server_ref.valid_access_tokens.add(new_access)
                            server_ref.refresh_to_client[new_refresh] = owner_cid
                            self._send_json(
                                200,
                                {
                                    "access_token": new_access,
                                    "refresh_token": new_refresh,
                                    "expires_in": server_ref.token_ttl_seconds,
                                    "token_type": "Bearer",
                                },
                            )
                            return

                        self._send_json(400, {"error": "unsupported_grant_type"})
                        return

                if parsed.path == "/mcp":
                    self._handle_mcp(raw_body)
                    return

                self._send_json(404, {"error": "not_found"})

            def _handle_mcp(self, raw_body: bytes) -> None:
                auth_hdr = self.headers.get("Authorization") or ""
                token = auth_hdr[len("Bearer ") :].strip() if auth_hdr.startswith("Bearer ") else ""
                rpc = json.loads(raw_body.decode("utf-8"))
                session_hdr = self.headers.get("Mcp-Session-Id") or ""

                with server_ref.lock:
                    server_ref.mcp_calls.append(
                        {
                            "token": token,
                            "session_id": session_hdr,
                            "accept": self.headers.get("Accept") or "",
                            "rpc": rpc,
                        }
                    )
                    token_ok = (
                        token in server_ref.valid_access_tokens
                        or token in server_ref.static_bearer_tokens
                    )
                    if not token_ok:
                        self._send_json(401, {"error": "invalid_token"})
                        return

                    method = rpc.get("method")
                    req_id = rpc.get("id")

                    if method == "initialize":
                        new_sid = f"mcp-sess-{secrets.token_hex(8)}"
                        server_ref.valid_mcp_sessions.add(new_sid)
                        resp_obj = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "protocolVersion": "2025-03-26",
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "mock-pdf-library", "version": "1.0.0"},
                            },
                        }
                        self._send_mcp_response(resp_obj, extra_headers={"mcp-session-id": new_sid})
                        return

                    if not session_hdr or session_hdr not in server_ref.valid_mcp_sessions:
                        self._send_json(404, {"error": "session_not_found"})
                        return

                    if method == "notifications/initialized":
                        server_ref.initialized_sessions.add(session_hdr)
                        self.send_response(202)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return

                    if method == "tools/call":
                        if session_hdr not in server_ref.initialized_sessions:
                            self._send_json(400, {"error": "session_not_initialized"})
                            return
                        params = rpc.get("params") or {}
                        tool_name = params.get("name", "")
                        args = params.get("arguments") or {}
                        force_err = server_ref.force_tool_is_error or (
                            tool_name == "concordance"
                            and str(args.get("doc_id") or "") in server_ref.fail_concordance_docs
                        )
                        hook = server_ref.tool_hook
                    else:
                        tool_name = ""
                        args = {}
                        force_err = False
                        hook = None

                if method == "tools/call":
                    hook_override = hook(tool_name, args) if hook is not None else None
                    with server_ref.lock:
                        if force_err:
                            result_obj = {
                                "content": [{"type": "text", "text": f"Simulated failure in {tool_name}"}],
                                "isError": True,
                            }
                        else:
                            text_out = (
                                hook_override
                                if hook_override is not None
                                else server_ref._execute_tool(tool_name, args)
                            )
                            result_obj = {
                                "content": [{"type": "text", "text": text_out}],
                                "isError": False,
                            }
                    self._send_mcp_response(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": result_obj,
                        }
                    )
                    return

                self._send_mcp_response(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Unknown method {method}"},
                    }
                )

            def _send_mcp_response(
                self,
                rpc_obj: dict[str, Any],
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                if server_ref.response_mode == "sse":
                    notif = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {"step": "working"},
                        }
                    )
                    main = json.dumps(rpc_obj)
                    sse_body = (
                        f": keep-alive comment\n"
                        f"event: message\n"
                        f"data: {notif}\n\n"
                        f"event: message\n"
                        f"data: {main}\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Content-Length", str(len(sse_body)))
                    if extra_headers:
                        for k, v in extra_headers.items():
                            self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(sse_body)
                else:
                    self._send_json(200, rpc_obj, extra_headers=extra_headers)

        self._httpd = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=lambda: self._httpd.serve_forever(poll_interval=0.05),
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def invalidate_access_tokens(self) -> None:
        with self.lock:
            self.valid_access_tokens.clear()

    def expire_mcp_sessions(self) -> None:
        with self.lock:
            self.valid_mcp_sessions.clear()
            self.initialized_sessions.clear()

    def _execute_tool(self, tool_name: str, args: dict[str, Any]) -> str:
        if tool_name == "list_documents":
            q = str(args.get("query") or "").lower()
            lines = []
            for doc_id, info in self.documents.items():
                if not q or q in doc_id.lower() or q in info["title"].lower() or q in info["author"].lower():
                    lines.append(f"{doc_id}: {info['title']} — {info['author']} ({info['pages']} pp.)")
            return "\n".join(lines) or "No matching documents."

        if tool_name == "document_info":
            doc_id = str(args.get("doc_id") or "")
            doc = self.documents.get(doc_id)
            if not doc:
                return f"Document '{doc_id}' not found."
            return (
                f"Title: {doc['title']}\n"
                f"Author: {doc['author']}\n"
                f"Pages: {doc['pages']}\n"
                f"TOC: 1. Substantivalism; 2. The Hole Story"
            )

        if tool_name == "read_pages":
            doc_id = str(args.get("doc_id") or "")
            start = int(args.get("start_page", 1))
            end = int(args.get("end_page", start))
            doc = self.documents.get(doc_id, {})
            pages_map = doc.get("text_by_page", {})
            chunks = []
            for p in range(start, end + 1):
                if p in pages_map:
                    chunks.append(f"{pages_map[p]} [rev={self.page_revision}]")
                else:
                    chunks.append(f"--- page {p} (printed {500 + p}) ---\nPage {p} text [rev={self.page_revision}].")
            return "\n\n".join(chunks)

        if tool_name == "concordance":
            doc_id = str(args.get("doc_id") or "")
            terms = str(args.get("terms") or "")
            if doc_id == "maudlin-1988":
                return (
                    f"Concordance in {doc_id} for '{terms}' [rev={self.page_revision}]:\n"
                    f"[p. 86] According to metric essentialism, spacetime points bear their spatiotemporal "
                    f"metric relations essentially rather than accidentally."
                )
            return (
                f"Concordance in {doc_id} for '{terms}' [rev={self.page_revision}]:\n"
                f"[p. 518] Diffeomorphic models represent the same physical situation."
            )

        if tool_name == "search":
            query = str(args.get("query") or "")
            doc_id = args.get("doc_id") or "all"
            if doc_id == "maudlin-1988":
                return (
                    f"Search hits for '{query}' (scope={doc_id}) [rev={self.page_revision}]:\n"
                    f"1. maudlin-1988 (printed p. 86): According to metric essentialism, spacetime points bear their spatiotemporal metric relations essentially."
                )
            if doc_id == "all":
                return (
                    f"Search hits for '{query}' (scope={doc_id}) [rev={self.page_revision}]:\n"
                    f"1. earman-norton-1987 (printed p. 518): Leibniz Equivalence: Diffeomorphic models represent the same physical situation.\n"
                    f"2. maudlin-1988 (printed p. 86): According to metric essentialism, spacetime points bear their spatiotemporal metric relations essentially."
                )
            return (
                f"Search hits for '{query}' (scope={doc_id}) [rev={self.page_revision}]:\n"
                f"1. earman-norton-1987 (printed p. 518): Leibniz Equivalence..."
            )

        if tool_name == "verify_quote":
            doc_id = str(args.get("doc_id") or "")
            quote = str(args.get("quote") or "")
            doc = self.documents.get(doc_id, {})
            full_corpus = " ".join(doc.get("text_by_page", {}).values())
            printed_page = "86" if doc_id == "maudlin-1988" else "518"
            if quote in full_corpus:
                return json.dumps(
                    {
                        "status": "exact",
                        "doc_id": doc_id,
                        "printed_page": printed_page,
                        "detail": f"EXACT MATCH in {doc_id} on printed page {printed_page}.",
                    }
                )
            if "diffeomorphic models represent" in quote.lower():
                return json.dumps(
                    {
                        "status": "near",
                        "similarity": 0.89,
                        "doc_id": doc_id,
                        "printed_page": "518",
                        "detail": f"NEAR MATCH (89%) in {doc_id} on printed page 518.",
                    }
                )
            return json.dumps(
                {
                    "status": "not_found",
                    "doc_id": doc_id,
                    "detail": f"NOT FOUND in {doc_id}.",
                }
            )

        return f"Unknown tool: {tool_name}"


class MockLLMServer:
    """Real HTTP mock supporting Gemini, Anthropic, and OpenAI JSON and SSE streaming wire formats."""

    def __init__(
        self,
        responder: Callable[[str, str, dict[str, str], dict[str, Any]], Any] | None = None,
    ) -> None:
        self.responder = responder
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self._httpd: _QuietThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "MockLLMServer":
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, data: Any) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse_chunks(self, chunks_iter: Any) -> None:
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.flush()
                    for piece in chunks_iter:
                        raw = piece.encode("utf-8") if isinstance(piece, str) else bytes(piece)
                        self.wfile.write(raw)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass

            @staticmethod
            def _format_provider_sse_frames(provider: str, text: str) -> list[bytes]:
                # Split response text into 3 incremental slices to exercise true streaming assembly.
                n = len(text)
                if n <= 3:
                    slices = [text]
                else:
                    cut1 = max(1, n // 3)
                    cut2 = max(cut1 + 1, (2 * n) // 3)
                    slices = [text[:cut1], text[cut1:cut2], text[cut2:]]

                frames: list[bytes] = []
                if provider == "gemini":
                    for chunk in slices:
                        payload = json.dumps({"candidates": [{"content": {"parts": [{"text": chunk}]}}]})
                        frames.append(f"data: {payload}\n\n".encode("utf-8"))
                elif provider == "anthropic":
                    frames.append(
                        f'event: message_start\ndata: {json.dumps({"type": "message_start", "message": {"id": "msg_1"}})}\n\n'.encode("utf-8")
                    )
                    frames.append(
                        f'event: content_block_start\ndata: {json.dumps({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})}\n\n'.encode("utf-8")
                    )
                    for chunk in slices:
                        payload = json.dumps(
                            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": chunk}}
                        )
                        frames.append(f"event: content_block_delta\ndata: {payload}\n\n".encode("utf-8"))
                    frames.append(
                        f'event: message_stop\ndata: {json.dumps({"type": "message_stop"})}\n\n'.encode("utf-8")
                    )
                else:
                    frames.append(
                        f'data: {json.dumps({"choices": [{"index": 0, "delta": {"role": "assistant"}}]})}\n\n'.encode("utf-8")
                    )
                    for chunk in slices:
                        payload = json.dumps({"choices": [{"index": 0, "delta": {"content": chunk}}]})
                        frames.append(f"data: {payload}\n\n".encode("utf-8"))
                    frames.append(b"data: [DONE]\n\n")
                return frames

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                hdrs = {k.lower(): v for k, v in self.headers.items()}

                provider = ""
                model = ""
                is_stream = False
                if parsed.path.startswith("/v1beta/models/") and parsed.path.endswith(":generateContent"):
                    provider = "gemini"
                    model = urllib.parse.unquote(
                        parsed.path[len("/v1beta/models/") : -len(":generateContent")]
                    )
                    is_stream = False
                elif parsed.path.startswith("/v1beta/models/") and parsed.path.endswith(":streamGenerateContent"):
                    provider = "gemini"
                    model = urllib.parse.unquote(
                        parsed.path[len("/v1beta/models/") : -len(":streamGenerateContent")]
                    )
                    is_stream = True
                elif parsed.path == "/v1/messages":
                    provider = "anthropic"
                    model = str(body.get("model") or "")
                    is_stream = bool(body.get("stream"))
                elif parsed.path == "/v1/chat/completions":
                    provider = "openai"
                    model = str(body.get("model") or "")
                    is_stream = bool(body.get("stream"))
                else:
                    self._send_json(404, {"error": f"Unknown mock LLM route: {parsed.path}"})
                    return

                with server_ref.lock:
                    server_ref.requests.append(
                        {
                            "provider": provider,
                            "model": model,
                            "path": parsed.path,
                            "query": parsed.query,
                            "query_params": query,
                            "stream": is_stream,
                            "headers": hdrs,
                            "body": body,
                        }
                    )

                if server_ref.responder is not None:
                    outcome = server_ref.responder(provider, model, hdrs, body)
                else:
                    outcome = json.dumps(
                        {
                            "job_state": "partial",
                            "fulfilled": ["Introduced the manifold M."],
                            "what_else_to_write": ["Connect M to primitive trans-world identity."],
                            "sentence_note": "1 of 3 target sentences used.",
                        }
                    )

                if isinstance(outcome, tuple):
                    status_code, err_text = outcome
                    self.send_response(status_code)
                    raw_err = err_text.encode("utf-8")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw_err)))
                    self.end_headers()
                    self.wfile.write(raw_err)
                    return

                if isinstance(outcome, dict):
                    if "sse_chunks" in outcome:
                        self._send_sse_chunks(outcome["sse_chunks"])
                        return
                    if "sse_raw" in outcome:
                        raw = outcome["sse_raw"]
                        self._send_sse_chunks([raw])
                        return
                    if "json_body" in outcome:
                        self._send_json(int(outcome.get("status", 200)), outcome["json_body"])
                        return

                if is_stream:
                    self._send_sse_chunks(self._format_provider_sse_frames(provider, str(outcome)))
                    return

                if provider == "gemini":
                    self._send_json(
                        200,
                        {"candidates": [{"content": {"parts": [{"text": outcome}]}}]},
                    )
                elif provider == "anthropic":
                    self._send_json(
                        200,
                        {"content": [{"type": "text", "text": outcome}]},
                    )
                else:
                    self._send_json(
                        200,
                        {"choices": [{"message": {"role": "assistant", "content": outcome}}]},
                    )

        self._httpd = _QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host, port = self._httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=lambda: self._httpd.serve_forever(poll_interval=0.05),
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


class RunningGlossServer:
    """Context manager running a full `GlossHTTPServer` inside an isolated `TemporaryDirectory`."""

    def __init__(
        self,
        *,
        enable_scheduler: bool = False,
        seed_if_empty: bool = True,
        ephemeral_only: bool = False,
        data_dir: str | Path | None = None,
    ) -> None:
        self._enable_scheduler = enable_scheduler
        self._seed_if_empty = seed_if_empty
        self._ephemeral_only = ephemeral_only
        self._external_data_dir = Path(data_dir) if data_dir is not None else None
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.data_dir: Path | None = None
        self.app: AppContext | None = None
        self.httpd: GlossHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "RunningGlossServer":
        if self._external_data_dir is not None:
            self.data_dir = self._external_data_dir
        else:
            self._tmpdir = tempfile.TemporaryDirectory(prefix="gloss-test-")
            self.data_dir = Path(self._tmpdir.name)
        self.app = AppContext(
            data_dir=self.data_dir,
            enable_scheduler=self._enable_scheduler,
            seed_if_empty=self._seed_if_empty,
            ephemeral_only=self._ephemeral_only,
            llm_timeout=10.0,
            library_timeout=10.0,
        )
        self.httpd = GlossHTTPServer(("127.0.0.1", 0), self.app, quiet=True)
        host, port = self.httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=lambda: self._thread_serve(),
            daemon=True,
        )
        self._thread.start()
        return self

    def _thread_serve(self) -> None:
        if self.httpd is not None:
            self.httpd.serve_forever(poll_interval=0.05)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self.app is not None:
            self.app.close()
        if self._tmpdir is not None:
            self._tmpdir.cleanup()

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
    ) -> tuple[int, dict[str, str], bytes]:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.getcode(), {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as exc:
            try:
                err_bytes = exc.read()
                hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                code = exc.code
            finally:
                exc.close()
            return code, hdrs, err_bytes

    def request_json(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        status, _, raw = self.request(method, path, body=body)
        return status, json.loads(raw.decode("utf-8")) if raw else None

    def open_sse(
        self,
        method: str,
        path: str,
        body: Any = None,
    ) -> tuple[int, dict[str, str], Any]:
        """Open a raw streaming HTTP connection returning `(status, headers, response_or_bytes)`."""
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Accept": "text/event-stream, application/json"}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=10.0)
            return resp.getcode(), {k.lower(): v for k, v in resp.headers.items()}, resp
        except urllib.error.HTTPError as exc:
            try:
                err_bytes = exc.read()
                hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                code = exc.code
            finally:
                exc.close()
            return code, hdrs, err_bytes

    @staticmethod
    def iter_sse_events(resp: Any) -> Any:
        """Read SSE `(event_name, parsed_json_or_str)` frames incrementally via `readline()`."""
        event_name = "message"
        data_lines: list[str] = []
        while True:
            raw_line = resp.readline()
            if not raw_line:
                if data_lines:
                    raw_data = "\n".join(data_lines)
                    try:
                        yield event_name, json.loads(raw_data)
                    except json.JSONDecodeError:
                        yield event_name, raw_data
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == "":
                if data_lines:
                    raw_data = "\n".join(data_lines)
                    try:
                        yield event_name, json.loads(raw_data)
                    except json.JSONDecodeError:
                        yield event_name, raw_data
                event_name = "message"
                data_lines = []
                continue
            if line.startswith(":"):
                continue
            field, sep, value = line.partition(":")
            if sep and value.startswith(" "):
                value = value[1:]
            if field == "event":
                event_name = value.strip() or "message"
            elif field == "data":
                data_lines.append(value)


WAVE1_SCHEMA_SQL = """
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    thesis TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    job TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_sections_paper_pos ON sections(paper_id, position);

CREATE TABLE paragraphs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    job TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_paragraphs_section_pos ON paragraphs(section_id, position);

CREATE TABLE parts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paragraph_id INTEGER NOT NULL REFERENCES paragraphs(id) ON DELETE CASCADE,
    job TEXT NOT NULL DEFAULT '',
    example_text TEXT NOT NULL DEFAULT '',
    draft_text TEXT NOT NULL DEFAULT '',
    sentence_count INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL,
    accuracy_status TEXT NOT NULL DEFAULT 'ungraded'
        CHECK (accuracy_status IN ('ungraded', 'green', 'yellow', 'red')),
    accuracy_summary TEXT NOT NULL DEFAULT '',
    accuracy_rationale TEXT NOT NULL DEFAULT '',
    accuracy_citations TEXT NOT NULL DEFAULT '[]',
    quote_verifications TEXT NOT NULL DEFAULT '[]',
    accuracy_checked_at TEXT,
    last_graded_hash TEXT NOT NULL DEFAULT '',
    coach_feedback TEXT,
    coach_seq INTEGER NOT NULL DEFAULT 0,
    coach_checked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_parts_paragraph_pos ON parts(paragraph_id, position);

CREATE TABLE readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    scope_type TEXT NOT NULL CHECK (scope_type IN ('paper', 'section', 'paragraph', 'part')),
    scope_id INTEGER NOT NULL,
    doc_id TEXT NOT NULL,
    doc_title TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('pages', 'concordance', 'search')),
    locator TEXT NOT NULL DEFAULT '',
    query_params TEXT NOT NULL DEFAULT '{}',
    content_text TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL
);
CREATE INDEX idx_readings_paper_scope ON readings(paper_id, scope_type, scope_id);

CREATE TABLE evaluation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    graded_hash TEXT NOT NULL,
    draft_snapshot TEXT NOT NULL,
    job_snapshot TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('green', 'yellow', 'red')),
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]',
    quote_verifications_json TEXT NOT NULL DEFAULT '[]',
    trigger_source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL
);
CREATE INDEX idx_eval_runs_part ON evaluation_runs(part_id, id DESC);
"""


def _wave1_reference_grade_hash(
    draft_text: str,
    job: str,
    cascaded_readings: list[dict[str, str]],
) -> str:
    """Independent Wave-1 reference SHA-256 grade hash formula."""
    norm_draft = " ".join((draft_text or "").split())
    if not norm_draft:
        return ""
    norm_job = " ".join((job or "").split())
    entries: list[str] = []
    for r in cascaded_readings:
        c_hash = hashlib.sha256(str(r.get("content_text") or "").encode("utf-8")).hexdigest()
        entries.append(
            json.dumps(
                [
                    str(r.get("doc_id") or ""),
                    str(r.get("kind") or ""),
                    str(r.get("locator") or ""),
                    c_hash,
                ],
                separators=(",", ":"),
                ensure_ascii=True,
            )
        )
    entries.sort()
    readings_digest = hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()
    payload = json.dumps(
        {
            "draft": norm_draft,
            "job": norm_job,
            "readings_digest": readings_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def build_authentic_wave1_data_dir(
    data_dir: str | Path,
    *,
    llm_base_url: str = "",
    library_base_url: str = "https://library.wave1.example.org",
    library_password: str = "wave1-scholar-pw",
    register_library_oauth_on: MockLibraryServer | None = None,
) -> dict[str, Any]:
    """Construct an authentic pre-existing Wave-1 data directory (`user_version=0`, `DELETE` mode, `0644`)."""
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "gloss.db"
    secrets_path = root / "secrets.json"

    norm_lib_url = library_base_url.rstrip("/")
    if norm_lib_url.lower().endswith("/mcp"):
        norm_lib_url = norm_lib_url[:-4].rstrip("/")

    oauth_client_id = "gloss-wave1-client"
    oauth_access_token = "at-wave1-live-token-4040"
    oauth_refresh_token = "rt-wave1-live-refresh-5050"
    if register_library_oauth_on is not None:
        with register_library_oauth_on.lock:
            register_library_oauth_on.registered_clients.add(oauth_client_id)
            register_library_oauth_on.valid_access_tokens.add(oauth_access_token)
            register_library_oauth_on.refresh_to_client[oauth_refresh_token] = oauth_client_id

    wave1_secrets = {
        "api_keys": {
            "gemini": "gem-wave1-key-1010",
            "anthropic": "ant-wave1-key-2020",
            "openai": "oai-wave1-key-3030",
        },
        "library_password": library_password,
        "library_bearer_token": "",
        "oauth_sessions": {
            norm_lib_url: {
                "client_id": oauth_client_id,
                "access_token": oauth_access_token,
                "refresh_token": oauth_refresh_token,
                "expires_at": time.time() + 3600.0,
                "token_type": "Bearer",
            }
        },
    }
    secrets_path.write_text(json.dumps(wave1_secrets, indent=2), encoding="utf-8")

    t0 = "2026-01-10T09:00:00.000+00:00"
    t1 = "2026-01-15T10:00:00.000+00:00"
    t2 = "2026-01-15T11:00:00.000+00:00"
    t3 = "2026-01-15T12:00:00.000+00:00"

    # Readings across all 4 scopes (paper, section, paragraph, part) and all 3 kinds (pages, concordance, search)
    r501 = {
        "id": 501,
        "paper_id": 101,
        "scope_type": "paper",
        "scope_id": 101,
        "doc_id": "earman-norton-1987",
        "doc_title": "Earman & Norton (1987)",
        "kind": "pages",
        "locator": "p. 518",
        "query_params": json.dumps({"start_page": 12, "end_page": 12, "raw": False}),
        "content_text": (
            "--- page 12 (printed 518) ---\n"
            "Leibniz Equivalence: Diffeomorphic models represent the same physical situation."
        ),
    }
    r502 = {
        "id": 502,
        "paper_id": 101,
        "scope_type": "section",
        "scope_id": 201,
        "doc_id": "earman-norton-1987",
        "doc_title": "Earman & Norton (1987)",
        "kind": "concordance",
        "locator": "concordance: Leibniz Equivalence (p. 518)",
        "query_params": json.dumps({"terms": "Leibniz Equivalence", "context": 1}),
        "content_text": "[p. 518] Diffeomorphic models represent the same physical situation.",
    }
    r503 = {
        "id": 503,
        "paper_id": 101,
        "scope_type": "paragraph",
        "scope_id": 301,
        "doc_id": "maudlin-1988",
        "doc_title": "Maudlin (1988)",
        "kind": "search",
        "locator": "search: metric essentialism",
        "query_params": json.dumps({"query": "metric essentialism", "doc_id": "maudlin-1988"}),
        "content_text": (
            "[maudlin-1988 \u00b7 p. 86] According to metric essentialism, spacetime points bear "
            "their spatiotemporal metric relations essentially."
        ),
    }
    r504 = {
        "id": 504,
        "paper_id": 101,
        "scope_type": "part",
        "scope_id": 401,
        "doc_id": "earman-norton-1987",
        "doc_title": "Earman & Norton (1987)",
        "kind": "pages",
        "locator": "p. 524",
        "query_params": json.dumps({"start_page": 13, "end_page": 13, "raw": False}),
        "content_text": "--- page 13 (printed 524) ---\nDeterminism may fail for a reason of physics.",
    }
    r505 = {
        "id": 505,
        "paper_id": 101,
        "scope_type": "part",
        "scope_id": 402,
        "doc_id": "maudlin-1988",
        "doc_title": "Maudlin (1988)",
        "kind": "pages",
        "locator": "p. 86",
        "query_params": json.dumps({"start_page": 5, "end_page": 5, "raw": False}),
        "content_text": (
            "--- page 5 (printed 86) ---\n"
            "According to metric essentialism, spacetime points bear their spatiotemporal "
            "metric relations essentially rather than accidentally."
        ),
    }

    r506 = {
        "id": 506,
        "paper_id": 102,
        "scope_type": "paper",
        "scope_id": 102,
        "doc_id": "stein-1967",
        "doc_title": "Stein (1967) Newtonian Space-Time",
        "kind": "pages",
        "locator": "p. 175",
        "query_params": json.dumps({"start_page": 2, "end_page": 2, "raw": False}),
        "content_text": "Stein neo-Newtonian spacetime extract.",
    }
    r507 = {
        "id": 507,
        "paper_id": 102,
        "scope_type": "section",
        "scope_id": 202,
        "doc_id": "newton-1687",
        "doc_title": "Newton Principia",
        "kind": "concordance",
        "locator": "concordance: bucket",
        "query_params": json.dumps({"terms": "bucket"}),
        "content_text": "Scholium bucket passage.",
    }
    r508 = {
        "id": 508,
        "paper_id": 102,
        "scope_type": "paragraph",
        "scope_id": 302,
        "doc_id": "earman-1989",
        "doc_title": "Earman (1989)",
        "kind": "search",
        "locator": "search: Galilean",
        "query_params": json.dumps({"query": "Galilean"}),
        "content_text": "Galilean affine structure.",
    }
    r509 = {
        "id": 509,
        "paper_id": 102,
        "scope_type": "part",
        "scope_id": 405,
        "doc_id": "newton-1687",
        "doc_title": "Newton Principia",
        "kind": "pages",
        "locator": "p. 10",
        "query_params": json.dumps({"start_page": 10, "end_page": 10, "raw": False}),
        "content_text": "Water climbs the sides of the vessel.",
    }

    p401_job = "State Leibniz Equivalence with an exact primary quotation."
    p401_draft = (
        'According to Earman and Norton, "Diffeomorphic models represent the same physical situation." '
        "Denying this principle multiplies empirically indistinguishable worlds."
    )
    p401_hash = _wave1_reference_grade_hash(p401_draft, p401_job, [r501, r502, r503, r504])
    p401_qvs = [
        {
            "quote": "Diffeomorphic models represent the same physical situation.",
            "best_match": "exact",
            "matched_doc_id": "earman-norton-1987",
            "matched_doc_title": "Earman & Norton (1987)",
            "page": "518",
            "detail": "EXACT MATCH in earman-norton-1987 on printed page 518.",
        }
    ]
    p401_cits = [
        {
            "source": "Earman & Norton (1987)",
            "locator": "p. 518",
            "note": "Exact Leibniz Equivalence principle & 100% fidelity_check",
        }
    ]

    p402_job = "Summarize Maudlin's metric essentialist reply within the 3-sentence budget."
    p402_draft = (
        'T. Maudlin (1988, p. 86) replies that "spacetime points bear their spatiotemporal '
        'metric relations essentially rather than accidentally." '
        "Under metric essentialism, dragging the metric tensor across M fails to generate a distinct possible world. "
        "Nevertheless, W. V. O. Quine (1948) cautions against unparsimonious modal commitments. "
        "Consequently, essentialists must still justify primitive modal profiles for vacuum points."
    )
    p402_hash = _wave1_reference_grade_hash(p402_draft, p402_job, [r501, r502, r503, r505])
    p402_qvs = [
        {
            "quote": (
                "spacetime points bear their spatiotemporal metric relations essentially "
                "rather than accidentally."
            ),
            "best_match": "exact",
            "matched_doc_id": "maudlin-1988",
            "matched_doc_title": "Maudlin (1988)",
            "page": "86",
            "detail": "EXACT MATCH in maudlin-1988 on printed page 86.",
        }
    ]
    p402_cits = [{"source": "Maudlin (1988)", "locator": "p. 86", "note": "Metric essentialism"}]

    p403_job = "Test an unsubstantiated attribution against Earman and Norton."
    p403_draft = (
        'Critics mistakenly claim that "Spacetime points vanish whenever observers blink twice." '
        "No primary source endorses that thesis."
    )
    p403_hash = _wave1_reference_grade_hash(p403_draft, p403_job, [r501, r502, r503])
    p403_qvs = [
        {
            "quote": "Spacetime points vanish whenever observers blink twice.",
            "best_match": "not_found",
            "matched_doc_id": "earman-norton-1987",
            "matched_doc_title": "Earman & Norton (1987)",
            "page": "",
            "detail": "NOT FOUND in earman-norton-1987.",
        }
    ]

    p404_job = "Conclude the opening paragraph by linking indeterminism to structuralism."

    p405_job = "Describe initial relative spin with flat water vs co-rotation with concave water."
    p405_draft = (
        "At release the bucket spins relative to flat water. "
        "At co-rotation relative motion vanishes while water climbs the walls."
    )
    p405_hash = _wave1_reference_grade_hash(p405_draft, p405_job, [r506, r507, r508, r509])

    p406_job = "Introduce neo-Newtonian affine connection."
    p406_draft = (
        "Galilean spacetime replaces absolute rest with a flat four-dimensional affine connection. "
        "Straight worldlines represent inertial trajectories. "
        "Curved worldlines represent true acceleration. "
        "Concave water tracks worldline curvature without privileged rest frames."
    )

    conn = sqlite3.connect(str(db_path))
    try:
        jmode = str(conn.execute("PRAGMA journal_mode = DELETE;").fetchone()[0]).lower()
        assert jmode == "delete", f"Expected DELETE journal_mode, got {jmode}"
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(WAVE1_SCHEMA_SQL)
        conn.execute("PRAGMA user_version = 0;")

        settings_items = {
            "frontier": {"provider": "openai", "model": "gpt-4.1", "base_url": llm_base_url},
            "fast": {
                "provider": "anthropic",
                "model": "claude-3-5-haiku-latest",
                "base_url": llm_base_url,
            },
            "example_slot": "frontier",
            "library_url": f"{norm_lib_url}/mcp/",
            "scheduler_enabled": False,
            "scheduler_interval_seconds": 1800,
        }
        for s_key, s_val in settings_items.items():
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                (s_key, json.dumps(s_val), t0),
            )

        conn.execute(
            "INSERT INTO papers (id, title, thesis, author, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                101,
                "Substantivalism & the Hole_Argument (100% $g_{ab}$)",
                "Manifold substantivalism induces underdetermination under hole diffeomorphisms.",
                "J. Earman & J. Norton",
                t0,
                t3,
            ),
        )
        conn.execute(
            "INSERT INTO papers (id, title, thesis, author, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                102,
                "Newton's Bucket and Neo-Newtonian Affine Structure",
                "Inertial curvature in Galilean spacetime explains concave water without absolute velocity.",
                "H. Stein",
                t0,
                t2,
            ),
        )

        conn.execute(
            "INSERT INTO sections (id, paper_id, title, job, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (201, 101, "1. The Hole Construction", "Set up manifold substantivalism and Leibniz Equivalence.", 0, t0, t3),
        )
        conn.execute(
            "INSERT INTO sections (id, paper_id, title, job, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (202, 102, "1. Bucket Stages", "Present Newton's rotating bucket stages.", 0, t0, t2),
        )

        conn.execute(
            "INSERT INTO paragraphs (id, section_id, job, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (301, 201, "Articulate Leibniz Equivalence, assess Maudlin's essentialism, and diagnose misquotes.", 0, t0, t3),
        )
        conn.execute(
            "INSERT INTO paragraphs (id, section_id, job, position, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (302, 202, "Contrast relative water-bucket motion with concave water deformation.", 0, t0, t2),
        )

        # Legacy coach_feedback format A (`job_state` / `what_else_to_write`)
        fb_format_a = {
            "job_state": "satisfied",
            "fulfilled": ["Quoted Leibniz Equivalence verbatim."],
            "what_else_to_write": [],
            "sentence_note": "2 of 3 sentences used.",
        }
        # Legacy coach_feedback format B (`complete_for_job` / `fulfilled_points` / `missing_next` / `scope_note`)
        fb_format_b_partial = {
            "complete_for_job": False,
            "fulfilled_points": ["Quoted Maudlin (1988, p. 86)."],
            "missing_next": ["Trim from 4 sentences down to 3 sentences."],
            "scope_note": "4 sentences exceeds the 1-3 sentence budget.",
        }
        fb_format_b_empty = {
            "complete_for_job": False,
            "fulfilled_points": [],
            "missing_next": ["Draft the concluding synthesis."],
            "scope_note": "Empty draft.",
        }
        fb_format_b_satisfied = {
            "complete_for_job": True,
            "fulfilled_points": ["Contrasted flat and concave stages."],
            "missing_next": [],
            "scope_note": "2 concise sentences.",
        }

        parts_rows = [
            (
                401,
                301,
                p401_job,
                "Earman and Norton formulate Leibniz Equivalence for diffeomorphic models.",
                p401_draft,
                2,
                0,
                "green",
                "Verified exact quote on printed p. 518.",
                "Matches Earman & Norton (1987, p. 518) verbatim.",
                json.dumps(p401_cits),
                json.dumps(p401_qvs),
                t1,
                p401_hash,
                json.dumps(fb_format_a),
                4,
                t1,
                t0,
                t1,
            ),
            (
                402,
                301,
                p402_job,
                "Maudlin treats spatiotemporal metric relations as essential to points.",
                p402_draft,
                4,
                1,
                "yellow",
                "Accurate Maudlin quote; Quine aside needs qualification.",
                "Maudlin p. 86 verified, but Quine (1948) link needs textual support.",
                json.dumps(p402_cits),
                json.dumps(p402_qvs),
                t2,
                p402_hash,
                json.dumps(fb_format_b_partial),
                7,
                t2,
                t0,
                t2,
            ),
            (
                403,
                301,
                p403_job,
                "",
                p403_draft,
                2,
                2,
                "red",
                "Direct quotation not found in attached primary sources.",
                "Fabricated blink quote does not occur in Earman & Norton (1987).",
                json.dumps([{"source": "Earman & Norton (1987)", "locator": "p. 518"}]),
                json.dumps(p403_qvs),
                t3,
                p403_hash,
                None,
                2,
                None,
                t0,
                t3,
            ),
            (
                404,
                301,
                p404_job,
                "",
                "",
                0,
                3,
                "ungraded",
                "",
                "",
                "[]",
                "[]",
                None,
                "",
                json.dumps(fb_format_b_empty),
                1,
                t0,
                t0,
                t0,
            ),
            (
                405,
                302,
                p405_job,
                "Water starts flat during relative spin and climbs at co-rotation.",
                p405_draft,
                2,
                0,
                "green",
                "Faithful summary of Principia Scholium.",
                "Matches Newton's bucket experiment stages.",
                json.dumps([{"source": "Newton Principia", "locator": "p. 10"}]),
                "[]",
                t2,
                p405_hash,
                json.dumps(fb_format_b_satisfied),
                3,
                t2,
                t0,
                t2,
            ),
            (
                406,
                302,
                p406_job,
                "",
                p406_draft,
                4,
                1,
                "ungraded",
                "",
                "",
                "[]",
                "[]",
                None,
                "",
                None,
                0,
                None,
                t0,
                t2,
            ),
        ]
        conn.executemany(
            """
            INSERT INTO parts (
                id, paragraph_id, job, example_text, draft_text, sentence_count, position,
                accuracy_status, accuracy_summary, accuracy_rationale,
                accuracy_citations, quote_verifications, accuracy_checked_at,
                last_graded_hash, coach_feedback, coach_seq, coach_checked_at,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            parts_rows,
        )

        for r in (r501, r502, r503, r504, r505, r506, r507, r508, r509):
            conn.execute(
                """
                INSERT INTO readings (
                    id, paper_id, scope_type, scope_id, doc_id, doc_title,
                    kind, locator, query_params, content_text, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["id"],
                    r["paper_id"],
                    r["scope_type"],
                    r["scope_id"],
                    r["doc_id"],
                    r["doc_title"],
                    r["kind"],
                    r["locator"],
                    r["query_params"],
                    r["content_text"],
                    t0,
                ),
            )

        # Multi-run evaluation_runs history (3 runs on 401, 2 runs on 402, 1 run on 403, 2 runs on 405)
        eval_rows = [
            (601, 101, 401, "old-h401-1", "Early rough draft.", p401_job, "openai", "gpt-4.1", "red", "Misquoted earlier.", "Early draft misquoted p. 518.", "[]", "[]", "manual_part", t0),
            (602, 101, 401, "old-h401-2", "Second draft.", p401_job, "openai", "gpt-4.1", "yellow", "Missing page citation.", "Paraphrase needed direct quote.", "[]", "[]", "scheduler", t0),
            (603, 101, 401, p401_hash, p401_draft, p401_job, "openai", "gpt-4.1", "green", "Verified exact quote on printed p. 518.", "Matches Earman & Norton (1987, p. 518) verbatim.", json.dumps(p401_cits), json.dumps(p401_qvs), "manual_sweep", t1),
            (604, 101, 402, "old-h402-1", "Early Maudlin draft.", p402_job, "openai", "gpt-4.1", "red", "Conflated haecceitism with essentialism.", "Reversed Maudlin's position.", "[]", "[]", "manual_part", t0),
            (605, 101, 402, p402_hash, p402_draft, p402_job, "openai", "gpt-4.1", "yellow", "Accurate Maudlin quote; Quine aside needs qualification.", "Maudlin p. 86 verified.", json.dumps(p402_cits), json.dumps(p402_qvs), "manual_sweep", t2),
            (606, 101, 403, p403_hash, p403_draft, p403_job, "openai", "gpt-4.1", "red", "Direct quotation not found in attached primary sources.", "Fabricated blink quote.", "[]", json.dumps(p403_qvs), "scheduler", t3),
            (607, 102, 405, "old-h405-1", "Bucket spins.", p405_job, "openai", "gpt-4.1", "yellow", "Omitted co-rotation stage.", "Add concave co-rotation stage.", "[]", "[]", "manual_part", t0),
            (608, 102, 405, p405_hash, p405_draft, p405_job, "openai", "gpt-4.1", "green", "Faithful summary of Principia Scholium.", "Matches Newton's bucket experiment stages.", json.dumps([{"source": "Newton Principia", "locator": "p. 10"}]), "[]", "manual_sweep", t2),
        ]
        conn.executemany(
            """
            INSERT INTO evaluation_runs (
                id, paper_id, part_id, graded_hash, draft_snapshot, job_snapshot,
                provider, model, status, summary, rationale,
                citations_json, quote_verifications_json, trigger_source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            eval_rows,
        )
        conn.commit()
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 0
        assert str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "delete"
    finally:
        conn.close()

    # Authenticate loose pre-upgrade Wave-1 permissions (0755 dir, 0644 db and secrets.json)
    os.chmod(root, 0o755)
    os.chmod(db_path, 0o644)
    os.chmod(secrets_path, 0o644)

    return {
        "data_dir": root,
        "db_path": db_path,
        "secrets_path": secrets_path,
        "norm_library_url": norm_lib_url,
        "oauth_client_id": oauth_client_id,
        "oauth_access_token": oauth_access_token,
        "oauth_refresh_token": oauth_refresh_token,
        "api_keys": dict(wave1_secrets["api_keys"]),
        "library_password": library_password,
        "hashes": {
            401: p401_hash,
            402: p402_hash,
            403: p403_hash,
            405: p405_hash,
        },
    }
