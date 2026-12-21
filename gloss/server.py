"""HTTP server, REST API router, and static UI asset handler for Gloss."""

from __future__ import annotations

import json
import re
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


class AppContext:
    """Container wiring database, config, external clients, services, and background scheduler."""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        db_path: str | Path | None = None,
        enable_scheduler: bool = True,
        seed_if_empty: bool = True,
        llm_timeout: float = 45.0,
        library_timeout: float = 30.0,
    ) -> None:
        resolved_dir, resolved_db, resolved_secrets = resolve_data_paths(
            data_dir=data_dir,
            db_path=db_path,
        )
        self.data_dir = resolved_dir
        self.db = Database(resolved_db)
        self.config = ConfigStore(self.db, resolved_secrets)
        self.llm = LLMClient(timeout_seconds=llm_timeout)
        self.library = LibraryMCPClient(self.config, timeout_seconds=library_timeout)

        self.coach = CoachService(self.db, self.config, self.llm)
        self.examples = ExampleGeneratorService(self.db, self.config, self.llm)
        self.readings = ReadingService(self.db, self.library, self.config)
        self.accuracy = AccuracyService(self.db, self.config, self.llm, self.library)
        self.part_structure = PartStructureService(self.db, self.config, self.llm)
        self.outline_parser = OutlineParserService(self.db, self.config, self.llm)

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
    """Multi-threaded HTTP server bound to an `AppContext`."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app: AppContext,
        *,
        quiet: bool = False,
    ) -> None:
        self.app = app
        self.quiet = quiet
        super().__init__(server_address, GlossRequestHandler)


def _parse_bool_param(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _opt_str(body: dict[str, Any], key: str) -> str | None:
    if key not in body or body[key] is None:
        return None
    if not isinstance(body[key], str):
        raise ValidationError(f"'{key}' must be a string.")
    return body[key]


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

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    # ------------------------------------------------------------------
    # HTTP method entrypoints
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    # ------------------------------------------------------------------
    # Response & Body Helpers
    # ------------------------------------------------------------------

    def _read_json_body(self, *, allow_empty: bool = True) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            if allow_empty:
                return {}
            raise ValidationError("Request body is required.")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError("Invalid Content-Length header.") from exc
        if length < 0 or length > MAX_JSON_BODY_BYTES:
            raise ValidationError("Request body exceeds maximum permitted size.")
        if length == 0:
            return {} if allow_empty else self._raise_empty_body()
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
            default_code = "not_found" if isinstance(exc, NotFoundError) else "internal_error"
            default_status = 404 if isinstance(exc, NotFoundError) else 500
            err_payload = {
                "error": self._redact_text(str(exc)),
                "code": getattr(exc, "code", default_code),
                "status": getattr(exc, "status_code", default_status),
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
            parsed_url = urllib.parse.urlsplit(self.path)
            raw_path = parsed_url.path
            unquoted_path = urllib.parse.unquote(raw_path)
            if "\x00" in unquoted_path or any(ord(ch) < 32 for ch in unquoted_path):
                self._send_error_json(400, "Invalid characters in request path.", code="bad_request")
                return
            path = raw_path.rstrip("/") if raw_path != "/" else "/"
            query = urllib.parse.parse_qs(parsed_url.query)

            if not path.startswith("/api/") and path != "/api":
                if method != "GET":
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
        except NotFoundError as exc:
            self._send_error_json(404, str(exc), code="not_found")
        except ValidationError as exc:
            self._send_error_json(400, str(exc), code="validation_error")
        except LLMError as exc:
            self._send_error_json(exc.status_code, str(exc), code=exc.code)
        except LibraryError as exc:
            self._send_error_json(exc.status_code, str(exc), code=exc.code)
        except ValueError as exc:
            self._send_error_json(400, str(exc), code="validation_error")
        except Exception as exc:
            self._send_error_json(500, f"Internal server error: {exc}", code="internal_error")

    def _handle_api(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        app = self.server.app

        # Health & Settings & Scheduler
        if path == "/api/health" and method == "GET":
            self._send_json(200, {"status": "ok", "version": __version__})
            return

        if path == "/api/settings":
            if method == "GET":
                self._send_json(200, app.config.get_public_settings())
                return
            if method == "PUT":
                body = self._read_json_body(allow_empty=False)
                updated = app.config.update_settings(body)
                if any(k in body for k in ("library_url", "library_password", "library_bearer_token")):
                    app.library.reset_mcp_session()
                if any(k in body for k in ("scheduler_enabled", "scheduler_interval_seconds")):
                    app.scheduler.notify_settings_changed()
                self._send_json(200, updated)
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        if path == "/api/scheduler/status" and method == "GET":
            self._send_json(200, app.scheduler.get_status())
            return

        if path == "/api/scheduler/run-now" and method == "POST":
            body = self._read_json_body(allow_empty=True)
            force = _opt_bool(body, "force", False)
            summary = app.scheduler.run_now(force=force)
            self._send_json(200, {"summary": summary, "scheduler": app.scheduler.get_status()})
            return

        # Templates & Papers root, Sample, & Import
        if path == "/api/templates":
            if method == "GET":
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
            if method == "GET":
                self._send_json(200, {"papers": app.db.list_papers()})
                return
            if method == "POST":
                body = self._read_json_body(allow_empty=False)
                paper = app.db.create_paper(
                    title=str(body.get("title") or ""),
                    thesis=str(body.get("thesis") or ""),
                    author=str(body.get("author") or ""),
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

        if path == "/api/papers/import" and method == "POST":
            body = self._read_json_body(allow_empty=False)
            fmt = str(body.get("format") or "auto")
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
            paper_id = int(m.group(1))
            if method == "GET":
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

        m = re.fullmatch(r"/api/papers/(\d+)/export", path)
        if m and method == "GET":
            paper_id = int(m.group(1))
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
                    {"Content-Disposition": f'attachment; filename="{slug}{suffix}.md"'},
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
                    {"Content-Disposition": f'attachment; filename="{slug}{suffix}.tex"'},
                )
                return
            if fmt == "json":
                content_str = export_outline_json(paper_tree)
                self._send_bytes(
                    200,
                    content_str.encode("utf-8"),
                    "application/json; charset=utf-8",
                    {"Content-Disposition": f'attachment; filename="{slug}-outline.json"'},
                )
                return
            raise ValidationError(f"Unsupported export format '{fmt}'. Expected markdown, latex, or json.")

        m = re.fullmatch(r"/api/papers/(\d+)/parse-outline", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            paper_id = int(m.group(1))
            body = self._read_json_body(allow_empty=False)
            raw_text = body["raw_text"] if "raw_text" in body else body.get("content")
            if raw_text is not None and not isinstance(raw_text, str):
                raise ValidationError("'raw_text'/'content' must be a string.")
            parsed_tree = body.get("parsed_tree")
            if parsed_tree is not None and not isinstance(parsed_tree, dict):
                raise ValidationError("'parsed_tree' must be a JSON object.")
            mode = str(body.get("mode") or "auto")
            apply_flag = _opt_bool(body, "apply", False)
            strategy = str(body.get("strategy") or "append")
            slot_name = str(body["slot"]) if body.get("slot") else None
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
        if m and method == "POST":
            paper_id = int(m.group(1))
            body = self._read_json_body(allow_empty=False)
            section = app.db.create_section(
                paper_id=paper_id,
                title=str(body.get("title") or ""),
                job=str(body.get("job") or ""),
                position=int(body["position"]) if body.get("position") is not None else None,
                init_children=_opt_bool(body, "init_children", True),
            )
            self._send_json(201, section)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/generate-examples", path)
        if m and method == "POST":
            paper_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            only_missing = _opt_bool(body, "only_missing", True)
            slot_name = str(body["slot"]) if body.get("slot") else None
            res = app.examples.generate_paper_examples(
                paper_id,
                only_missing=only_missing,
                slot_name=slot_name,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/papers/(\d+)/accuracy-sweep", path)
        if m and method == "POST":
            paper_id = int(m.group(1))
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
            paper_id = int(m.group(1))
            if method == "GET":
                raw_part_id = (query.get("part_id") or [None])[0]
                part_id = int(raw_part_id) if raw_part_id is not None else None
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
            section_id = int(m.group(1))
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                sec = app.db.update_section(
                    section_id,
                    title=_opt_str(body, "title"),
                    job=_opt_str(body, "job"),
                    position=int(body["position"]) if body.get("position") is not None else None,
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
        if m and method == "POST":
            section_id = int(m.group(1))
            body = self._read_json_body(allow_empty=False)
            sec = app.db.move_section(
                section_id,
                position=int(body["position"]) if body.get("position") is not None else None,
                direction=str(body["direction"]) if body.get("direction") is not None else None,
            )
            self._send_json(200, sec)
            return

        m = re.fullmatch(r"/api/sections/(\d+)/paragraphs", path)
        if m and method == "POST":
            section_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            para = app.db.create_paragraph(
                section_id=section_id,
                job=str(body.get("job") or ""),
                position=int(body["position"]) if body.get("position") is not None else None,
                init_children=_opt_bool(body, "init_children", True),
            )
            self._send_json(201, para)
            return

        m = re.fullmatch(r"/api/sections/(\d+)/generate-examples", path)
        if m and method == "POST":
            section_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            res = app.examples.generate_section_examples(
                section_id,
                only_missing=_opt_bool(body, "only_missing", True),
                slot_name=str(body["slot"]) if body.get("slot") else None,
            )
            self._send_json(200, res)
            return

        # Paragraphs
        m = re.fullmatch(r"/api/paragraphs/(\d+)", path)
        if m:
            paragraph_id = int(m.group(1))
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                para = app.db.update_paragraph(
                    paragraph_id,
                    job=_opt_str(body, "job"),
                    position=int(body["position"]) if body.get("position") is not None else None,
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
        if m and method == "POST":
            paragraph_id = int(m.group(1))
            body = self._read_json_body(allow_empty=False)
            para = app.db.move_paragraph(
                paragraph_id,
                position=int(body["position"]) if body.get("position") is not None else None,
                direction=str(body["direction"]) if body.get("direction") is not None else None,
            )
            self._send_json(200, para)
            return

        m = re.fullmatch(r"/api/paragraphs/(\d+)/parts", path)
        if m and method == "POST":
            paragraph_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            part = app.db.create_part(
                paragraph_id=paragraph_id,
                job=str(body.get("job") or ""),
                example_text=str(body.get("example_text") or ""),
                draft_text=str(body.get("draft_text") or ""),
                position=int(body["position"]) if body.get("position") is not None else None,
            )
            self._send_json(201, part)
            return

        m = re.fullmatch(r"/api/paragraphs/(\d+)/rollup", path)
        if m:
            paragraph_id = int(m.group(1))
            if method == "GET":
                self._send_json(200, app.coach.get_paragraph_rollup_status(paragraph_id))
                return
            if method == "POST":
                body = self._read_json_body(allow_empty=True)
                raw_use_ai = body.get("use_ai")
                if raw_use_ai is not None and not isinstance(raw_use_ai, bool):
                    raise ValidationError("'use_ai' must be a boolean.")
                raw_force = body.get("force", False)
                if not isinstance(raw_force, bool):
                    raise ValidationError("'force' must be a boolean.")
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

        # Parts & Part AI actions
        m = re.fullmatch(r"/api/parts/(\d+)", path)
        if m:
            part_id = int(m.group(1))
            if method == "GET":
                self._send_json(200, app.db.get_part(part_id))
                return
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                part = app.db.update_part(
                    part_id,
                    job=_opt_str(body, "job"),
                    example_text=_opt_str(body, "example_text"),
                    draft_text=_opt_str(body, "draft_text"),
                    position=int(body["position"]) if body.get("position") is not None else None,
                )
                self._send_json(200, part)
                return
            if method == "DELETE":
                app.db.delete_part(part_id)
                self._send_json(200, {"deleted": True, "id": part_id})
                return
            self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
            return

        m = re.fullmatch(r"/api/parts/(\d+)/move", path)
        if m and method == "POST":
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=False)
            part = app.db.move_part(
                part_id,
                position=int(body["position"]) if body.get("position") is not None else None,
                direction=str(body["direction"]) if body.get("direction") is not None else None,
            )
            self._send_json(200, part)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/split", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            raw_sent_idx = body.get("sentence_index")
            raw_split_at = body.get("split_at")
            if raw_sent_idx is not None and (isinstance(raw_sent_idx, bool) or not isinstance(raw_sent_idx, int)):
                raise ValidationError("'sentence_index' must be an integer.")
            if raw_split_at is not None and (isinstance(raw_split_at, bool) or not isinstance(raw_split_at, int)):
                raise ValidationError("'split_at' must be an integer.")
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
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=False)
            raw_target = body.get("target_part_id")
            if raw_target is not None and (isinstance(raw_target, bool) or not isinstance(raw_target, int)):
                raise ValidationError("'target_part_id' must be an integer.")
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
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            placement = str(body.get("placement") or "after")
            use_ai = _opt_bool(body, "use_ai", False)
            mode = _opt_str(body, "mode")
            slot_name = str(body["slot"]) if body.get("slot") else None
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
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            draft_text = body["draft_text"] if "draft_text" in body else None
            if draft_text is not None and not isinstance(draft_text, str):
                raise ValidationError("'draft_text' must be a string or null.")
            raw_seq = body.get("seq")
            if isinstance(raw_seq, bool):
                raise ValidationError("'seq' must be an integer.")
            seq = int(raw_seq) if raw_seq is not None else None
            # Validates part existence (404) & fast slot config (400) before sending SSE headers.
            stream = app.coach.stream_coach_part(part_id, draft_text=draft_text, seq=seq)
            self._send_sse_stream(stream)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/coach", path)
        if m:
            if method != "POST":
                self._send_error_json(405, "Method not allowed.", code="method_not_allowed")
                return
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            draft_text = body["draft_text"] if "draft_text" in body else None
            if draft_text is not None and not isinstance(draft_text, str):
                raise ValidationError("'draft_text' must be a string or null.")
            raw_seq = body.get("seq")
            if isinstance(raw_seq, bool):
                raise ValidationError("'seq' must be an integer.")
            seq = int(raw_seq) if raw_seq is not None else None
            res = app.coach.coach_part(part_id, draft_text=draft_text, seq=seq)
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/generate-example", path)
        if m and method == "POST":
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            slot_name = str(body["slot"]) if body.get("slot") else None
            part = app.examples.generate_part_example(part_id, slot_name=slot_name)
            self._send_json(200, {"part": part})
            return

        m = re.fullmatch(r"/api/parts/(\d+)/accuracy-check", path)
        if m and method == "POST":
            part_id = int(m.group(1))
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
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            raw_page = body.get("page")
            if raw_page is not None:
                if isinstance(raw_page, bool) or not isinstance(raw_page, int) or raw_page < 1:
                    raise ValidationError("'page' must be a positive integer.")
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
            part_id = int(m.group(1))
            body = self._read_json_body(allow_empty=True)
            raw_terms = body.get("terms")
            if raw_terms is not None:
                if isinstance(raw_terms, list):
                    if not all(isinstance(x, str) for x in raw_terms):
                        raise ValidationError("'terms' list entries must be strings.")
                elif not isinstance(raw_terms, str):
                    raise ValidationError("'terms' must be a string or list of strings.")
            raw_limit = body.get("limit", 8)
            if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
                raise ValidationError("'limit' must be a positive integer.")
            include_concordance = _opt_bool(body, "include_concordance", True)
            res = app.readings.suggest_readings_for_part(
                part_id,
                query=_opt_str(body, "query"),
                terms=raw_terms,
                doc_id=_opt_str(body, "doc_id"),
                folder=_opt_str(body, "folder") or "",
                limit=raw_limit,
                include_concordance=include_concordance,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/parts/(\d+)/evaluations", path)
        if m and method == "GET":
            part_id = int(m.group(1))
            self._send_json(200, {"evaluations": app.db.list_part_evaluations(part_id)})
            return

        # Readings
        m = re.fullmatch(r"/api/readings/(\d+)", path)
        if m:
            reading_id = int(m.group(1))
            if method == "GET":
                self._send_json(200, app.db.get_reading(reading_id))
                return
            if method in ("PATCH", "PUT"):
                body = self._read_json_body(allow_empty=False)
                updated = app.db.update_reading(
                    reading_id,
                    scope_type=_opt_str(body, "scope_type"),
                    scope_id=int(body["scope_id"]) if body.get("scope_id") is not None else None,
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
        if m and method == "POST":
            reading_id = int(m.group(1))
            refreshed = app.readings.refresh_reading(reading_id)
            self._send_json(200, refreshed)
            return

        # PDF Library MCP Endpoints
        if path == "/api/library/connect" and method == "POST":
            body = self._read_json_body(allow_empty=True)
            res = app.library.connect_and_verify(
                force_reauth=_opt_bool(body, "force_reauth", False)
            )
            self._send_json(200, res)
            return

        if path == "/api/library/documents" and method == "GET":
            q = (query.get("query") or [""])[0]
            limit = int((query.get("limit") or ["60"])[0])
            offset = int((query.get("offset") or ["0"])[0])
            verbose = _parse_bool_param((query.get("verbose") or [None])[0], default=False)
            res = app.library.list_documents(
                query=q,
                limit=limit,
                offset=offset,
                verbose=verbose,
            )
            self._send_json(200, res)
            return

        m = re.fullmatch(r"/api/library/documents/(.+)", path)
        if m and method == "GET":
            doc_id = urllib.parse.unquote(m.group(1))
            res = app.library.document_info(doc_id)
            self._send_json(200, res)
            return

        if path == "/api/library/search" and method == "POST":
            body = self._read_json_body(allow_empty=False)
            res = app.library.search(
                query=str(body.get("query") or ""),
                doc_id=str(body["doc_id"]) if body.get("doc_id") else None,
                folder=str(body.get("folder") or ""),
                limit=int(body.get("limit", 20)),
                offset=int(body.get("offset", 0)),
                by_work=_opt_bool(body, "by_work", False),
            )
            self._send_json(200, res)
            return

        if path == "/api/library/concordance" and method == "POST":
            body = self._read_json_body(allow_empty=False)
            res = app.library.concordance(
                doc_id=str(body.get("doc_id") or ""),
                terms=str(body.get("terms") or ""),
                context=int(body.get("context", 1)),
                limit=int(body.get("limit", 40)),
                offset=int(body.get("offset", 0)),
                pages=str(body.get("pages") or ""),
            )
            self._send_json(200, res)
            return

        if path == "/api/library/read-pages" and method == "POST":
            body = self._read_json_body(allow_empty=False)
            if body.get("start_page") is None:
                raise ValidationError("'start_page' is required.")
            res = app.library.read_pages(
                doc_id=str(body.get("doc_id") or ""),
                start_page=int(body["start_page"]),
                end_page=int(body["end_page"]) if body.get("end_page") is not None else None,
                raw=_opt_bool(body, "raw", False),
            )
            self._send_json(200, res)
            return

        if path == "/api/library/verify-quote" and method == "POST":
            body = self._read_json_body(allow_empty=False)
            doc_id = str(body.get("doc_id") or "")
            quote_str = str(body.get("quote") or "")
            page = int(body["page"]) if body.get("page") is not None else None
            res = app.library.verify_quote(doc_id=doc_id, quote=quote_str, page=page)
            interpreted = interpret_verify_quote_result(
                quote=quote_str,
                doc_id=doc_id,
                doc_title=str(body.get("doc_title") or doc_id),
                tool_output=res,
            )
            self._send_json(200, self._redact_value({**res, "verification": interpreted}))
            return

        self._send_error_json(404, f"API route not found: {method} {path}", code="not_found")
