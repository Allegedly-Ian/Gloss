"""HTTP server, REST API router, and static UI asset handler for Gloss."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .config import ConfigStore, resolve_data_paths
from .db import Database, NotFoundError, ValidationError
from .export import render_paper_latex, render_paper_markdown, slugify_filename
from .library_mcp import LibraryError, LibraryMCPClient, interpret_verify_quote_result
from .llm import LLMClient, LLMError
from .outline_io import export_outline_json, parse_outline
from .scheduler import AccuracyScheduler
from .seed import DEFAULT_TEMPLATE_ID, ensure_seeded, list_templates, seed_sample_paper
from .services import (
    AccuracyService,
    CoachService,
    DiagnosticsService,
    ExampleGeneratorService,
    OutlineParserService,
    PartStructureService,
    ReadingService,
)

STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()

MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

MAX_JSON_BODY_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_SQLITE_INT = (1 << 63) - 1
_MIN_SQLITE_INT = -(1 << 63)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class _HTTPStatusError(Exception):
    def __init__(self, status_code: int, message: str, code: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _is_loopback_host(host: str) -> bool:
    clean = (host or "").strip().lower().strip("[]")
    if not clean or clean in _LOOPBACK_HOSTS:
        return bool(clean)
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _parse_host_header(raw_host: str, default_port: int) -> tuple[str, int] | None:
    val = (raw_host or "").strip()
    if not val or any(ch.isspace() or ord(ch) < 32 for ch in val):
        return None
    if val.startswith("["):
        end_bracket = val.find("]")
        if end_bracket == -1:
            return None
        host = val[1:end_bracket].lower()
        rest = val[end_bracket + 1 :]
        if not rest:
            return host, default_port
        if not rest.startswith(":") or not rest[1:].isdigit():
            return None
        return host, int(rest[1:])
    if val.count(":") == 1:
        host, port_s = val.rsplit(":", 1)
        if not host or not port_s.isdigit():
            return None
        return host.lower(), int(port_s)
    if ":" in val:
        # Bare IPv6 literal without brackets
        try:
            ipaddress.IPv6Address(val)
            return val.lower(), default_port
        except ValueError:
            return None
    return val.lower(), default_port


def _detect_address_family(host: str, port: int) -> int:
    clean = (host or "").strip().strip("[]")
    if not clean:
        return socket.AF_INET
    try:
        addr = ipaddress.ip_address(clean)
        return socket.AF_INET6 if isinstance(addr, ipaddress.IPv6Address) else socket.AF_INET
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(clean, port, type=socket.SOCK_STREAM)
    except OSError:
        return socket.AF_INET
    families = {info[0] for info in infos}
    if socket.AF_INET in families:
        return socket.AF_INET
    if socket.AF_INET6 in families:
        return socket.AF_INET6
    return socket.AF_INET


class AppContext:
    """Container wiring database, config, external clients, services, and background scheduler."""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        enable_scheduler: bool = True,
        seed_if_empty: bool = True,
        ephemeral_only: bool = False,
        llm_timeout: float = 45.0,
        library_timeout: float = 30.0,
    ) -> None:
        resolved_dir, resolved_db, resolved_secrets = resolve_data_paths(
            data_dir=data_dir,
            db_path=db_path,
        )
        self.data_dir = resolved_dir
        self.db = Database(resolved_db)
        self.config = ConfigStore(self.db, resolved_secrets, ephemeral_only=ephemeral_only)
        self.llm = LLMClient(timeout_seconds=llm_timeout)
        self.library = LibraryMCPClient(self.config, timeout_seconds=library_timeout)

        self.coach = CoachService(self.db, self.config, self.llm)
        self.examples = ExampleGeneratorService(self.db, self.config, self.llm)
        self.readings = ReadingService(self.db, self.library, self.config)
        self.accuracy = AccuracyService(self.db, self.config, self.llm, self.library)
        self.part_structure = PartStructureService(self.db, self.config, self.llm)
        self.outline_parser = OutlineParserService(self.db, self.config, self.llm)
        self.diagnostics = DiagnosticsService(self.db)

        if seed_if_empty:
            ensure_seeded(self.db)

        self.scheduler = AccuracyScheduler(
            self.config,
            self.accuracy,
            autostart=enable_scheduler,
        )

    def close(self) -> None:
        self.scheduler.stop()


class GlossHTTPServer(ThreadingHTTPServer):
    """Multi-threaded HTTP server bound to an `AppContext` (IPv4 and IPv6 capable)."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app: AppContext,
        *,
        quiet: bool = False,
    ) -> None:
        host, port = server_address[0], server_address[1]
        self.address_family = _detect_address_family(host, port)
        self.app = app
        self.quiet = quiet
        self.is_loopback_bind = _is_loopback_host(host)
        super().__init__(server_address, GlossRequestHandler)


def _parse_bool_param(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_path_id(raw: str, name: str = "id") -> int:
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValidationError(f"Invalid {name}.") from exc
    if val < 1 or val > _MAX_SQLITE_INT:
        raise ValidationError(f"'{name}' is out of supported range.")
    return val


def _opt_str(body: dict[str, Any], key: str) -> str | None:
    if key not in body or body[key] is None:
        return None
    if not isinstance(body[key], str):
        raise ValidationError(f"'{key}' must be a string.")
    return body[key]


def _str_default(body: dict[str, Any], key: str, default: str = "") -> str:
    val = _opt_str(body, key)
    return default if val is None else val


def _opt_int(
    body: dict[str, Any],
    key: str,
    *,
    default: int | None = None,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int | None:
    if key not in body or body[key] is None:
        return default
    val = body[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"'{key}' must be an integer.")
    if val < _MIN_SQLITE_INT or val > _MAX_SQLITE_INT:
        raise ValidationError(f"'{key}' is out of supported integer range.")
    if min_val is not None and val < min_val:
        raise ValidationError(f"'{key}' must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise ValidationError(f"'{key}' must be <= {max_val}.")
    return val


def _req_int(
    body: dict[str, Any],
    key: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if key not in body or body[key] is None:
        raise ValidationError(f"'{key}' is required.")
    val = _opt_int(body, key, min_val=min_val, max_val=max_val)
    assert val is not None
    return val


def _query_int(
    query: dict[str, list[str]],
    key: str,
    *,
    default: int | None = None,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int | None:
    raw_list = query.get(key)
    if not raw_list:
        return default
    raw = (raw_list[0] or "").strip()
    if not raw:
        return default
    if not re.fullmatch(r"[+-]?\d+", raw):
        raise ValidationError(f"Query parameter '{key}' must be an integer.")
    val = int(raw)
    if val < _MIN_SQLITE_INT or val > _MAX_SQLITE_INT:
        raise ValidationError(f"Query parameter '{key}' is out of supported integer range.")
    if min_val is not None and val < min_val:
        raise ValidationError(f"Query parameter '{key}' must be >= {min_val}.")
    if max_val is not None and val > max_val:
        raise ValidationError(f"Query parameter '{key}' must be <= {max_val}.")
    return val


def _opt_bool(body: dict[str, Any], key: str, default: bool) -> bool:
    if key not in body:
        return default
    val = body[key]
    if not isinstance(val, bool):
        raise ValidationError(f"'{key}' must be a boolean.")
    return val


class GlossRequestHandler(BaseHTTPRequestHandler):
    """REST `/api/*` and static UI request router."""

    server: GlossHTTPServer
    timeout = 30.0

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    # ------------------------------------------------------------------
    # HTTP method entrypoints
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    # ------------------------------------------------------------------
    # Host / Origin / CSRF & Body Helpers
    # ------------------------------------------------------------------

    def _validate_host_and_origin(self, method: str) -> None:
        bound_port = int(self.server.server_address[1])
        raw_host = self.headers.get("Host")
        parsed_host: tuple[str, int] | None = None
        if raw_host is not None:
            parsed_host = _parse_host_header(raw_host, default_port=bound_port)
            if parsed_host is None:
                raise _HTTPStatusError(400, "Malformed Host header.", "bad_request")
            if self.server.is_loopback_bind and not _is_loopback_host(parsed_host[0]):
                raise _HTTPStatusError(
                    403,
                    "Forbidden Host header for loopback Gloss server.",
                    "forbidden_host",
                )

        if method in ("POST", "PUT", "PATCH", "DELETE"):
            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                raise _HTTPStatusError(
                    403,
                    "Cross-site mutating requests are not permitted.",
                    "forbidden_origin",
                )

            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    raise _HTTPStatusError(
                        403,
                        "Null-origin mutating requests are not permitted.",
                        "forbidden_origin",
                    )
                parsed_origin = urllib.parse.urlsplit(origin)
                if parsed_origin.scheme not in ("http", "https") or not parsed_origin.hostname:
                    raise _HTTPStatusError(
                        403,
                        "Malformed Origin header.",
                        "forbidden_origin",
                    )
                origin_host = parsed_origin.hostname.lower().strip("[]")
                origin_port = parsed_origin.port or (
                    443 if parsed_origin.scheme == "https" else 80
                )
                expected_host = (
                    parsed_host[0]
                    if parsed_host is not None
                    else str(self.server.server_address[0]).lower().strip("[]")
                )
                expected_port = parsed_host[1] if parsed_host is not None else bound_port
                same_host = origin_host == expected_host or (
                    _is_loopback_host(origin_host) and _is_loopback_host(expected_host)
                )
                if not same_host or origin_port != expected_port:
                    raise _HTTPStatusError(
                        403,
                        "Cross-origin mutating requests are not permitted.",
                        "forbidden_origin",
                    )

    def _read_chunked_body(self) -> bytes:
        buf = bytearray()
        while True:
            size_line = self.rfile.readline(4096)
            if not size_line:
                raise ValidationError("Unexpected EOF in chunked request body.")
            size_str = size_line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_str, 16)
            except ValueError as exc:
                raise ValidationError("Malformed chunk size in request body.") from exc
            if chunk_size < 0:
                raise ValidationError("Malformed negative chunk size.")
            if chunk_size == 0:
                # Drain optional trailer lines up to empty line.
                while True:
                    trailer = self.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            if len(buf) + chunk_size > MAX_JSON_BODY_BYTES:
                raise _HTTPStatusError(
                    413,
                    "Request body exceeds maximum permitted size.",
                    "payload_too_large",
                )
            chunk = self.rfile.read(chunk_size)
            if len(chunk) < chunk_size:
                raise ValidationError("Truncated chunk in request body.")
            buf.extend(chunk)
            crlf = self.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                raise ValidationError("Malformed chunk terminator in request body.")
        return bytes(buf)

    def _validate_json_content_type(self) -> None:
        raw_ct = (self.headers.get("Content-Type") or "").strip()
        if not raw_ct:
            return
        media_type = raw_ct.split(";", 1)[0].strip().lower()
        if media_type != "application/json" and not media_type.endswith("+json"):
            raise _HTTPStatusError(
                415,
                f"Unsupported Content-Type '{media_type}'. Expected 'application/json'.",
                "unsupported_media_type",
            )

    def _read_json_body(self, *, allow_empty: bool = True) -> dict[str, Any]:
        transfer_enc = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if "chunked" in transfer_enc:
            self._validate_json_content_type()
            raw_bytes = self._read_chunked_body()
            if not raw_bytes.strip():
                return {} if allow_empty else self._raise_empty_body()
        else:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                if allow_empty:
                    return {}
                raise ValidationError("Request body is required.")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValidationError("Invalid Content-Length header.") from exc
            if length < 0:
                raise ValidationError("Invalid Content-Length header.")
            if length > MAX_JSON_BODY_BYTES:
                raise _HTTPStatusError(
                    413,
                    "Request body exceeds maximum permitted size.",
                    "payload_too_large",
                )
            if length == 0:
                return {} if allow_empty else self._raise_empty_body()
            self._validate_json_content_type()
            raw_bytes = self.rfile.read(length)
            if not raw_bytes.strip():
                return {} if allow_empty else self._raise_empty_body()

        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("Malformed JSON in request body.") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("JSON request body must be an object.")
        return parsed

    @staticmethod
    def _raise_empty_body() -> dict[str, Any]:
        raise ValidationError("Request body cannot be empty.")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Client aborted request mid-flight (e.g., AbortController during live coaching).
            pass

    def _send_json(self, status: int, payload: Any) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            encoded,
            "application/json; charset=utf-8",
            {"Cache-Control": "no-store"},
        )

    def _redact_text(self, message: str) -> str:
        try:
            return self.server.app.config.redact_all_secrets(message)
        except Exception:
            return message

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact_text(value)
        if isinstance(value, list):
            return [self._redact_value(item) for item in value]
        if isinstance(value, dict):
            return {k: self._redact_value(v) for k, v in value.items()}
        return value

    def _send_error_json(self, status: int, message: str, code: str = "error") -> None:
        self._send_json(status, {"error": self._redact_text(message), "code": code})

    def _send_sse_stream(self, events: Any) -> None:
        """Stream flushed Server-Sent Events over HTTP/1.0 without `Content-Length`."""
        self.close_connection = True
        headers_sent = False
        try:
            try:
                self.connection.settimeout(120.0)
            except OSError:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            headers_sent = True

            for event_name, payload in events:
                out_payload = payload
                if event_name == "error" and isinstance(payload, dict) and isinstance(payload.get("error"), str):
                    out_payload = {**payload, "error": self._redact_text(payload["error"])}
                frame = (
                    f"event: {event_name}\n"
                    f"data: {json.dumps(out_payload, ensure_ascii=False)}\n\n"
                ).encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            # Client closed the stream mid-flight (e.g., AbortController during rapid typing).
            pass
        except Exception as exc:
            if not headers_sent:
                raise
            # Never let post-header exceptions fall through to `_send_error_json`.
            if isinstance(exc, NotFoundError):
                status, code, msg = 404, "not_found", self._redact_text(str(exc))
            elif isinstance(exc, ValidationError):
                status, code, msg = 400, "validation_error", self._redact_text(str(exc))
            elif isinstance(exc, (LLMError, LibraryError)):
                status, code, msg = exc.status_code, exc.code, self._redact_text(str(exc))
            else:
                status, code, msg = 500, "internal_error", self._redact_text(str(exc))
            err_payload = {
                "error": msg,
                "code": code,
                "status": status,
            }
            try:
                frame = (
                    "event: error\n"
                    f"data: {json.dumps(err_payload, ensure_ascii=False)}\n\n"
                ).encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
        finally:
            close_fn = getattr(events, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Static Asset Serving
    # ------------------------------------------------------------------

    def _serve_static(self, rel_path: str) -> None:
        # Reject control/NUL bytes and explicit parent-traversal tokens before path resolution.
        unquoted = urllib.parse.unquote(rel_path)
        if "\x00" in unquoted or any(ord(ch) < 32 for ch in unquoted):
            self._send_error_json(400, "Invalid characters in static path.", code="bad_request")
            return
        parts = [seg for seg in unquoted.replace("\\", "/").split("/") if seg]
        if any(seg in ("..", ".") for seg in parts):
            self._send_error_json(403, "Path traversal denied.", code="forbidden")
            return

        try:
            candidate = (
                STATIC_DIR.joinpath(*parts) if parts else (STATIC_DIR / "index.html")
            ).resolve()
        except (OSError, ValueError):
            self._send_error_json(400, "Invalid static asset path.", code="bad_request")
            return
        if not candidate.is_relative_to(STATIC_DIR):
            self._send_error_json(403, "Path traversal denied.", code="forbidden")
            return
        if not candidate.is_file():
            self._send_error_json(404, "Static asset not found.", code="not_found")
            return

        content_type = MIME_TYPES.get(candidate.suffix.lower(), "application/octet-stream")
        data = candidate.read_bytes()
        self._send_bytes(
            200,
            data,
            content_type,
            {"Cache-Control": "no-cache"},
        )

    # ------------------------------------------------------------------
    # Central Dispatcher
    # ------------------------------------------------------------------

    def _dispatch(self, method: str) -> None:
        try:
            self._validate_host_and_origin(method)
            parsed_url = urllib.parse.urlsplit(self.path)
            raw_path = parsed_url.path
            unquoted_path = urllib.parse.unquote(raw_path)
            if "\x00" in unquoted_path or any(ord(ch) < 32 for ch in unquoted_path):
                self._send_error_json(400, "Invalid characters in request path.", code="bad_request")
                return
            path = raw_path.rstrip("/") if raw_path != "/" else "/"
            query = urllib.parse.parse_qs(parsed_url.query)

            if not path.startswith("/api/") and path != "/api":
                if method not in ("GET", "HEAD"):
                    self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                    return
                if path in ("/", "/index.html"):
                    self._serve_static("index.html")
                    return
                if raw_path.startswith("/static/"):
                    self._serve_static(raw_path[len("/static/") :])
                    return
                if path == "/favicon.ico":
                    self._send_bytes(204, b"", "image/x-icon")
                    return
                self._send_error_json(404, "Route not found.", code="not_found")
                return

            self._handle_api(method, path, query)
        except _HTTPStatusError as exc:
            self._send_error_json(exc.status_code, str(exc), code=exc.code)
        except NotFoundError as exc:
            self._send_error_json(404, str(exc), code="not_found")
        except ValidationError as exc:
            self._send_error_json(400, str(exc), code="validation_error")
        except LLMError as exc:
            self._send_error_json(exc.status_code, str(exc), code=exc.code)
        except LibraryError as exc:
            self._send_error_json(exc.status_code, str(exc), code=exc.code)
        except (ValueError, OverflowError) as exc:
            self._send_error_json(400, str(exc), code="validation_error")
        except Exception as exc:
            self._send_error_json(500, f"Internal server error: {exc}", code="internal_error")

    def _handle_api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        app = self.server.app
        is_get = method in ("GET", "HEAD")

        # Health & Settings & Scheduler
        if path == "/api/health":
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            self._send_json(200, {"status": "ok", "version": __version__})
            return

        if path == "/api/settings":
            if is_get:
                self._send_json(200, app.config.get_public_settings())
                return
            if method == "PUT":
                body = self._read_json_body(allow_empty=False)
                prev_lib = app.config.get_library_credentials()
                updated = app.config.update_settings(body)
                next_lib = app.config.get_library_credentials()
                if (
                    next_lib["library_url"] != prev_lib["library_url"]
                    or next_lib["creds_epoch"] != prev_lib["creds_epoch"]
                ):
                    app.library.reset_mcp_session()
                if any(k in body for k in ("scheduler_enabled", "scheduler_interval_seconds")):
                    app.scheduler.notify_settings_changed()
                self._send_json(200, updated)
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        if path == "/api/scheduler/status":
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            self._send_json(200, app.scheduler.get_status())
            return

        if path == "/api/scheduler/run-now":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=True)
            force = _opt_bool(body, "force", False)
            summary = app.scheduler.run_now(force=force)
            self._send_json(200, {"summary": summary, "scheduler": app.scheduler.get_status()})
            return

        # Templates & Papers root, Sample, & Import
        if path == "/api/templates":
            if is_get:
                self._send_json(
                    200,
                    {
                        "templates": list_templates(),
                        "default_template": DEFAULT_TEMPLATE_ID,
                    },
                )
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        if path == "/api/papers":
            if is_get:
                self._send_json(200, {"papers": app.db.list_papers()})
                return
            if method == "POST":
                body = self._read_json_body(allow_empty=False)
                paper = app.db.create_paper(
                    title=_str_default(body, "title"),
                    thesis=_str_default(body, "thesis"),
                    author=_str_default(body, "author"),
                    init_structure=_opt_bool(body, "init_structure", True),
                )
                self._send_json(201, paper)
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        if path == "/api/papers/sample":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=True)
            raw_tpl = body.get("template") if "template" in body else body.get("template_id")
            if raw_tpl is not None and not isinstance(raw_tpl, str):
                raise ValidationError("'template' must be a string.")
            paper = seed_sample_paper(app.db, template_id=raw_tpl)
            self._send_json(201, paper)
            return

        if path == "/api/papers/from-template":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=True)
            if "template" in body:
                raw_tpl = body.get("template")
            elif "template_id" in body:
                raw_tpl = body.get("template_id")
            else:
                raw_tpl = body.get("slug")
            if raw_tpl is not None and not isinstance(raw_tpl, str):
                raise ValidationError("'template' must be a string.")
            paper = seed_sample_paper(app.db, template_id=raw_tpl)
            self._send_json(201, paper)
            return

        if path == "/api/papers/import":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=False)
            fmt = _str_default(body, "format", "auto")
            content = body.get("content")
            if content is None:
                raise ValidationError("Outline import requires 'content'.")
            parsed_tree = parse_outline(content, fmt=fmt)
            paper = app.db.create_paper_from_tree(parsed_tree)
            self._send_json(201, paper)
            return

        # Paper detail & paper-scoped actions
        m = re.fullmatch(r"/api/papers/(\d+)", path)
        if m:
            paper_id = _parse_path_id(m.group(1), "paper_id")
            if is_get:
                self._send_json(200, app.db.get_paper_tree(paper_id))
                return
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                updated = app.db.update_paper(
                    paper_id,
                    title=_opt_str(body, "title"),
                    thesis=_opt_str(body, "thesis"),
                    author=_opt_str(body, "author"),
                )
                self._send_json(200, updated)
                return
            if method == "DELETE":
                app.db.delete_paper(paper_id)
                self._send_json(200, {"deleted": True, "id": paper_id})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/papers/(\d+)/diagnostics", path)
        if m:
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            self._send_json(200, app.diagnostics.diagnose_paper(paper_id))
            return

        m = re.fullmatch(r"/api/papers/(\d+)/accuracy-preview", path)
        if m:
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            res = app.accuracy.preview_paper_sweep(
                paper_id,
                scheduler_status=app.scheduler.get_status(),
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/duplicate", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            body = self._read_json_body(allow_empty=True)
            title = _opt_str(body, "title")
            cloned = app.db.duplicate_paper(paper_id, title=title)
            self._send_json(201, cloned)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/export", path)
        if m:
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            fmt = (query.get("format") or ["markdown"])[0].strip().lower()
            include_placeholders = _parse_bool_param(
                (query.get("include_placeholders") or [None])[0],
                default=False,
            )
            mode = (query.get("mode") or ["clean"])[0].strip().lower()
            include_footnotes = _parse_bool_param(
                (query.get("include_footnotes") or [None])[0],
                default=False,
            )
            paper_tree = app.db.get_paper_tree(paper_id)
            slug = slugify_filename(paper_tree.get("title", "paper"))
            suffix = "-annotated" if mode == "annotated" else ""
            if fmt in ("markdown", "md"):
                content_str = render_paper_markdown(
                    paper_tree,
                    include_placeholders=include_placeholders,
                    mode=mode,
                    include_footnotes=include_footnotes,
                )
                self._send_bytes(
                    200,
                    content_str.encode("utf-8"),
                    "text/markdown; charset=utf-8",
                    {
                        "Content-Disposition": f'attachment; filename="{slug}{suffix}.md"',
                        "Cache-Control": "no-store",
                    },
                )
                return
            if fmt in ("latex", "tex"):
                content_str = render_paper_latex(
                    paper_tree,
                    include_placeholders=include_placeholders,
                    mode=mode,
                    include_footnotes=include_footnotes,
                )
                self._send_bytes(
                    200,
                    content_str.encode("utf-8"),
                    "application/x-tex; charset=utf-8",
                    {
                        "Content-Disposition": f'attachment; filename="{slug}{suffix}.tex"',
                        "Cache-Control": "no-store",
                    },
                )
                return
            if fmt == "json":
                content_str = export_outline_json(paper_tree)
                self._send_bytes(
                    200,
                    content_str.encode("utf-8"),
                    "application/json; charset=utf-8",
                    {
                        "Content-Disposition": f'attachment; filename="{slug}-outline.json"',
                        "Cache-Control": "no-store",
                    },
                )
                return
            raise ValidationError(f"Unsupported export format '{fmt}'. Expected markdown, latex, or json.")

        m = re.fullmatch(r"/api/papers/(\d+)/parse-outline", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            body = self._read_json_body(allow_empty=False)
            raw_text = body["raw_text"] if "raw_text" in body else body.get("content")
            if raw_text is not None and not isinstance(raw_text, str):
                raise ValidationError("'raw_text'/'content' must be a string.")
            parsed_tree = body.get("parsed_tree")
            if parsed_tree is not None and not isinstance(parsed_tree, dict):
                raise ValidationError("'parsed_tree' must be a JSON object.")
            mode = _str_default(body, "mode", "auto")
            apply_flag = _opt_bool(body, "apply", False)
            strategy = _str_default(body, "strategy", "append")
            slot_name = _opt_str(body, "slot")
            res = app.outline_parser.parse_paper_outline(
                paper_id,
                raw_text=raw_text,
                mode=mode,
                apply=apply_flag,
                strategy=strategy,
                parsed_tree=parsed_tree,
                slot_name=slot_name,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/sections", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            body = self._read_json_body(allow_empty=False)
            section = app.db.create_section(
                paper_id=paper_id,
                title=_str_default(body, "title"),
                job=_str_default(body, "job"),
                position=_opt_int(body, "position", min_val=0),
                init_children=_opt_bool(body, "init_children", True),
            )
            self._send_json(201, section)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/generate-examples", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            body = self._read_json_body(allow_empty=True)
            only_missing = _opt_bool(body, "only_missing", True)
            slot_name = _opt_str(body, "slot")
            res = app.examples.generate_paper_examples(
                paper_id,
                only_missing=only_missing,
                slot_name=slot_name,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/accuracy-sweep", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = _parse_path_id(m.group(1), "paper_id")
            body = self._read_json_body(allow_empty=True)
            force = _opt_bool(body, "force", False)
            res = app.accuracy.sweep_paper(
                paper_id,
                force=force,
                trigger_source="manual_sweep",
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/readings", path)
        if m:
            paper_id = _parse_path_id(m.group(1), "paper_id")
            if is_get:
                part_id = _query_int(query, "part_id", default=None, min_val=1)
                self._send_json(200, {"readings": app.db.list_readings(paper_id, part_id=part_id)})
                return
            if method == "POST":
                body = self._read_json_body(allow_empty=False)
                reading = app.readings.attach_reading(paper_id, body)
                self._send_json(201, reading)
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        # Sections
        m = re.fullmatch(r"/api/sections/(\d+)", path)
        if m:
            section_id = _parse_path_id(m.group(1), "section_id")
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                sec = app.db.update_section(
                    section_id,
                    title=_opt_str(body, "title"),
                    job=_opt_str(body, "job"),
                    position=_opt_int(body, "position", min_val=0),
                )
                self._send_json(200, sec)
                return
            if method == "DELETE":
                app.db.delete_section(section_id)
                self._send_json(200, {"deleted": True, "id": section_id})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/sections/(\d+)/move", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            section_id = _parse_path_id(m.group(1), "section_id")
            body = self._read_json_body(allow_empty=False)
            sec = app.db.move_section(
                section_id,
                position=_opt_int(body, "position", min_val=0),
                direction=_opt_str(body, "direction"),
            )
            self._send_json(200, sec)
            return

        m = re.fullmatch(r"/api/sections/(\d+)/paragraphs", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            section_id = _parse_path_id(m.group(1), "section_id")
            body = self._read_json_body(allow_empty=True)
            para = app.db.create_paragraph(
                section_id=section_id,
                job=_str_default(body, "job"),
                position=_opt_int(body, "position", min_val=0),
                init_children=_opt_bool(body, "init_children", True),
            )
            self._send_json(201, para)
            return

        m = re.fullmatch(r"/api/sections/(\d+)/generate-examples", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            section_id = _parse_path_id(m.group(1), "section_id")
            body = self._read_json_body(allow_empty=True)
            res = app.examples.generate_section_examples(
                section_id,
                only_missing=_opt_bool(body, "only_missing", True),
                slot_name=_opt_str(body, "slot"),
            )
            self._send_json(200, res)
            return

        # Paragraphs
        m = re.fullmatch(r"/api/paragraphs/(\d+)", path)
        if m:
            paragraph_id = _parse_path_id(m.group(1), "paragraph_id")
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                para = app.db.update_paragraph(
                    paragraph_id,
                    job=_opt_str(body, "job"),
                    position=_opt_int(body, "position", min_val=0),
                )
                self._send_json(200, para)
                return
            if method == "DELETE":
                app.db.delete_paragraph(paragraph_id)
                self._send_json(200, {"deleted": True, "id": paragraph_id})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/paragraphs/(\d+)/move", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paragraph_id = _parse_path_id(m.group(1), "paragraph_id")
            body = self._read_json_body(allow_empty=False)
            para = app.db.move_paragraph(
                paragraph_id,
                position=_opt_int(body, "position", min_val=0),
                direction=_opt_str(body, "direction"),
            )
            self._send_json(200, para)
            return

        m = re.fullmatch(r"/api/paragraphs/(\d+)/parts", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paragraph_id = _parse_path_id(m.group(1), "paragraph_id")
            body = self._read_json_body(allow_empty=True)
            part = app.db.create_part(
                paragraph_id=paragraph_id,
                job=_str_default(body, "job"),
                example_text=_str_default(body, "example_text"),
                draft_text=_str_default(body, "draft_text"),
                position=_opt_int(body, "position", min_val=0),
            )
            self._send_json(201, part)
            return

        m = re.fullmatch(r"/api/paragraphs/(\d+)/rollup", path)
        if m:
            paragraph_id = _parse_path_id(m.group(1), "paragraph_id")
            if is_get:
                self._send_json(200, app.coach.get_paragraph_rollup_status(paragraph_id))
                return
            if method == "POST":
                body = self._read_json_body(allow_empty=True)
                raw_use_ai = body.get("use_ai")
                if raw_use_ai is not None and not isinstance(raw_use_ai, bool):
                    raise ValidationError("'use_ai' must be a boolean.")
                raw_force = _opt_bool(body, "force", False)
                mode = _opt_str(body, "mode")
                slot_name = _opt_str(body, "slot")
                res = app.coach.evaluate_paragraph_rollup(
                    paragraph_id,
                    use_ai=raw_use_ai,
                    mode=mode,
                    force=raw_force,
                    slot_name=slot_name,
                )
                self._send_json(200, res)
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        # Parts & Part AI / Revision actions
        m = re.fullmatch(r"/api/parts/(\d+)", path)
        if m:
            part_id = _parse_path_id(m.group(1), "part_id")
            if is_get:
                self._send_json(200, app.db.get_part(part_id))
                return
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                part = app.db.update_part(
                    part_id,
                    job=_opt_str(body, "job"),
                    example_text=_opt_str(body, "example_text"),
                    draft_text=_opt_str(body, "draft_text"),
                    position=_opt_int(body, "position", min_val=0),
                )
                self._send_json(200, part)
                return
            if method == "DELETE":
                app.db.delete_part(part_id)
                self._send_json(200, {"deleted": True, "id": part_id})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/parts/(\d+)/revisions", path)
        if m:
            part_id = _parse_path_id(m.group(1), "part_id")
            if is_get:
                revisions = app.db.list_part_revisions(part_id)
                self._send_json(200, {"part_id": part_id, "revisions": revisions})
                return
            if method == "POST":
                body = self._read_json_body(allow_empty=True)
                reason = _str_default(body, "reason", "manual").strip() or "manual"
                rev = app.db.create_part_revision(part_id, reason=reason)
                self._send_json(201, {"part_id": part_id, "revision": rev})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/parts/(\d+)/revisions/(\d+)/restore", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            rev_id = _parse_path_id(m.group(2), "rev_id")
            body = self._read_json_body(allow_empty=True)
            restore_job = _opt_bool(body, "restore_job", False)
            res = app.db.restore_part_revision(part_id, rev_id, restore_job=restore_job)
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/adopt-example", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            self._read_json_body(allow_empty=True)
            res = app.db.adopt_part_example(part_id)
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/move", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=False)
            raw_para_id = _opt_int(body, "paragraph_id", min_val=1)
            raw_target_para_id = _opt_int(body, "target_paragraph_id", min_val=1)
            if (
                raw_para_id is not None
                and raw_target_para_id is not None
                and raw_para_id != raw_target_para_id
            ):
                raise ValidationError(
                    "Conflicting 'paragraph_id' and 'target_paragraph_id' values."
                )
            target_paragraph_id = (
                raw_para_id if raw_para_id is not None else raw_target_para_id
            )
            moved = app.db.move_part(
                part_id,
                position=_opt_int(body, "position", min_val=0),
                direction=_opt_str(body, "direction"),
                target_paragraph_id=target_paragraph_id,
            )
            self._send_json(200, moved)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/split", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            raw_sent_idx = _opt_int(body, "sentence_index")
            raw_split_at = _opt_int(body, "split_at")
            res = app.part_structure.split_part(
                part_id,
                sentence_index=raw_sent_idx,
                split_at=raw_split_at,
                draft_text=_opt_str(body, "draft_text"),
                left_job=_opt_str(body, "left_job"),
                right_job=_opt_str(body, "right_job") if "right_job" in body else _opt_str(body, "new_job"),
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/merge", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=False)
            raw_target = _opt_int(body, "target_part_id", min_val=1)
            res = app.part_structure.merge_parts(
                part_id,
                direction=_opt_str(body, "direction"),
                target_part_id=raw_target,
                merged_job=_opt_str(body, "merged_job") if "merged_job" in body else _opt_str(body, "job"),
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/insert-bridge", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            placement = _str_default(body, "placement", "after")
            use_ai = _opt_bool(body, "use_ai", False)
            mode = _opt_str(body, "mode")
            slot_name = _opt_str(body, "slot")
            res = app.part_structure.insert_bridge(
                part_id,
                placement=placement,
                job=_opt_str(body, "job"),
                use_ai=use_ai,
                mode=mode,
                slot_name=slot_name,
            )
            self._send_json(201, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/coach/stream", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            draft_text = _opt_str(body, "draft_text")
            seq = _opt_int(body, "seq", min_val=0)
            # Validates part existence (404) & fast slot config (400) before sending SSE headers.
            stream = app.coach.stream_coach_part(part_id, draft_text=draft_text, seq=seq)
            self._send_sse_stream(stream)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/coach", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            draft_text = _opt_str(body, "draft_text")
            seq = _opt_int(body, "seq", min_val=0)
            res = app.coach.coach_part(part_id, draft_text=draft_text, seq=seq)
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/generate-example", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            slot_name = _opt_str(body, "slot")
            part = app.examples.generate_part_example(part_id, slot_name=slot_name)
            self._send_json(200, {"part": part})
            return

        m = re.fullmatch(r"/api/parts/(\d+)/accuracy-check", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            force = _opt_bool(body, "force", True)
            res = app.accuracy.evaluate_part(
                part_id,
                force=force,
                trigger_source="manual_part",
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/verify-quotes", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            raw_page = _opt_int(body, "page", min_val=1)
            res = app.accuracy.verify_part_quotes(
                part_id,
                doc_id=_opt_str(body, "doc_id"),
                doc_title=_opt_str(body, "doc_title"),
                page=raw_page,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/suggest-readings", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            body = self._read_json_body(allow_empty=True)
            raw_terms = body.get("terms")
            if raw_terms is not None:
                if isinstance(raw_terms, list):
                    if not all(isinstance(x, str) for x in raw_terms):
                        raise ValidationError("'terms' list entries must be strings.")
                elif not isinstance(raw_terms, str):
                    raise ValidationError("'terms' must be a string or list of strings.")
            raw_limit = _opt_int(body, "limit", default=8, min_val=1, max_val=20)
            assert raw_limit is not None
            include_concordance = _opt_bool(body, "include_concordance", True)
            res = app.readings.suggest_readings_for_part(
                part_id,
                query=_opt_str(body, "query"),
                terms=raw_terms,
                doc_id=_opt_str(body, "doc_id"),
                folder=_str_default(body, "folder"),
                limit=raw_limit,
                include_concordance=include_concordance,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/evaluations", path)
        if m:
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = _parse_path_id(m.group(1), "part_id")
            self._send_json(200, {"evaluations": app.db.list_part_evaluations(part_id)})
            return

        # Readings
        m = re.fullmatch(r"/api/readings/(\d+)", path)
        if m:
            reading_id = _parse_path_id(m.group(1), "reading_id")
            if is_get:
                self._send_json(200, app.db.get_reading(reading_id))
                return
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                updated = app.db.update_reading(
                    reading_id,
                    scope_type=_opt_str(body, "scope_type"),
                    scope_id=_opt_int(body, "scope_id", min_val=1),
                    doc_title=_opt_str(body, "doc_title"),
                    locator=_opt_str(body, "locator"),
                )
                self._send_json(200, updated)
                return
            if method == "DELETE":
                app.db.delete_reading(reading_id)
                self._send_json(200, {"deleted": True, "id": reading_id})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/readings/(\d+)/refresh", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            reading_id = _parse_path_id(m.group(1), "reading_id")
            refreshed = app.readings.refresh_reading(reading_id)
            self._send_json(200, refreshed)
            return

        # PDF Library MCP Endpoints (all proxy responses redacted before returning)
        if path == "/api/library/connect":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=True)
            res = app.library.connect_and_verify(
                force_reauth=_opt_bool(body, "force_reauth", False)
            )
            self._send_json(200, self._redact_value(res))
            return

        if path == "/api/library/documents":
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            q = (query.get("query") or [""])[0]
            limit = _query_int(query, "limit", default=60, min_val=1, max_val=200)
            offset = _query_int(query, "offset", default=0, min_val=0)
            assert limit is not None and offset is not None
            verbose = _parse_bool_param((query.get("verbose") or [None])[0], default=False)
            res = app.library.list_documents(
                query=q,
                limit=limit,
                offset=offset,
                verbose=verbose,
            )
            self._send_json(200, self._redact_value(res))
            return

        m = re.fullmatch(r"/api/library/documents/(.+)", path)
        if m:
            if not is_get:
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            doc_id = urllib.parse.unquote(m.group(1))
            res = app.library.document_info(doc_id)
            self._send_json(200, self._redact_value(res))
            return

        if path == "/api/library/search":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=False)
            limit = _opt_int(body, "limit", default=20, min_val=1, max_val=200)
            offset = _opt_int(body, "offset", default=0, min_val=0)
            assert limit is not None and offset is not None
            res = app.library.search(
                query=_str_default(body, "query"),
                doc_id=_opt_str(body, "doc_id"),
                folder=_str_default(body, "folder"),
                limit=limit,
                offset=offset,
                by_work=_opt_bool(body, "by_work", False),
            )
            self._send_json(200, self._redact_value(res))
            return

        if path == "/api/library/concordance":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=False)
            context = _opt_int(body, "context", default=1, min_val=0, max_val=20)
            limit = _opt_int(body, "limit", default=40, min_val=1, max_val=200)
            offset = _opt_int(body, "offset", default=0, min_val=0)
            assert context is not None and limit is not None and offset is not None
            res = app.library.concordance(
                doc_id=_str_default(body, "doc_id"),
                terms=_str_default(body, "terms"),
                context=context,
                limit=limit,
                offset=offset,
                pages=_str_default(body, "pages"),
            )
            self._send_json(200, self._redact_value(res))
            return

        if path == "/api/library/read-pages":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=False)
            start_page = _req_int(body, "start_page", min_val=1)
            end_page = _opt_int(body, "end_page", default=None, min_val=1)
            if end_page is not None and end_page < start_page:
                raise ValidationError("'end_page' must be >= 'start_page'.")
            res = app.library.read_pages(
                doc_id=_str_default(body, "doc_id"),
                start_page=start_page,
                end_page=end_page,
                raw=_opt_bool(body, "raw", False),
            )
            self._send_json(200, self._redact_value(res))
            return

        if path == "/api/library/verify-quote":
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            body = self._read_json_body(allow_empty=False)
            doc_id = _str_default(body, "doc_id")
            quote_str = _str_default(body, "quote")
            page = _opt_int(body, "page", default=None, min_val=1)
            res = app.library.verify_quote(doc_id=doc_id, quote=quote_str, page=page)
            interpreted = interpret_verify_quote_result(
                quote=quote_str,
                doc_id=doc_id,
                doc_title=_str_default(body, "doc_title") or doc_id,
                tool_output=res,
            )
            self._send_json(200, self._redact_value({**res, "verification": interpreted}))
            return

        self._send_error_json(404, f"API route not found: {method} {path}", code="not_found")
