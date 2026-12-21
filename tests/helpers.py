"""In-process ThreadingHTTPServer mocks for PDF Library OAuth2+MCP, LLM providers, and Gloss."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import tempfile
import threading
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
    ) -> None:
        self._enable_scheduler = enable_scheduler
        self._seed_if_empty = seed_if_empty
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self.data_dir: Path | None = None
        self.app: AppContext | None = None
        self.httpd: GlossHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def __enter__(self) -> "RunningGlossServer":
        self._tmpdir = tempfile.TemporaryDirectory(prefix="gloss-test-")
        self.data_dir = Path(self._tmpdir.name)
        self.app = AppContext(
            data_dir=self.data_dir,
            enable_scheduler=self._enable_scheduler,
            seed_if_empty=self._seed_if_empty,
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
