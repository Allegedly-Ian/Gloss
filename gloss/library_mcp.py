"""PDF Library OAuth 2.1 + PKCE + Streamable HTTP MCP client (`Allegedly-Ian/Library`)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import http.cookiejar
import itertools
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any

from . import __version__
from .config import normalize_library_url, validate_http_url
from .llm import redact_secret

if TYPE_CHECKING:
    from .config import ConfigStore

OAUTH_REDIRECT_URI = "http://127.0.0.1/gloss/oauth/callback"
MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_MCP_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_OAUTH_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB


class LibraryError(RuntimeError):
    """Base error for PDF Library OAuth / MCP operations."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        code: str = "library_error",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class LibraryConfigError(LibraryError):
    """Raised when Library URL or credentials are not configured."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=400, code="library_not_configured")


class LibraryAuthError(LibraryError):
    """Raised on OAuth 2.1 / PKCE / password login or token exchange failures."""

    def __init__(self, message: str, *, status_code: int = 401) -> None:
        super().__init__(message, status_code=status_code, code="library_auth_error")


class LibraryMCPError(LibraryError):
    """Raised on Streamable HTTP MCP protocol or transport errors."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message, status_code=status_code, code="library_mcp_error")


class LibraryToolError(LibraryMCPError):
    """Raised when an MCP tool call returns `isError: true`."""

    def __init__(self, message: str, *, tool_name: str = "") -> None:
        super().__init__(message, status_code=502)
        self.code = "library_tool_error"
        self.tool_name = tool_name


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses directly without following Location headers."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None

    def http_error_301(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return fp

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return fp

    def http_error_303(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return fp

    def http_error_307(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return fp

    def http_error_308(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        return fp


def _assert_http_endpoint(url: str, *, label: str = "endpoint") -> str:
    """Validate that an outbound OAuth/MCP URL uses `http` or `https` with a non-empty host."""
    cleaned = (url or "").strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise LibraryAuthError(f"Invalid PDF Library {label} URL.", status_code=400)
    parsed = urllib.parse.urlsplit(cleaned)
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise LibraryAuthError(
            f"Unsupported URL scheme for PDF Library {label}: only http/https are allowed.",
            status_code=400,
        )
    return cleaned


def _url_origin(url: str) -> tuple[str, str]:
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, f"{host}:{port}"


def _read_bounded(resp: Any, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(min(65536, max_bytes - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise LibraryMCPError("PDF Library response exceeded maximum permitted size.")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_jsonrpc_response(obj: Any) -> bool:
    return isinstance(obj, dict) and ("result" in obj or "error" in obj)


def _match_jsonrpc_response_in_parsed(
    parsed: Any,
    expected_id: int | str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Extract matching JSON-RPC response (`result`/`error` present) from an object or batch list."""
    candidates: list[dict[str, Any]] = []
    if isinstance(parsed, dict):
        if _is_jsonrpc_response(parsed):
            if expected_id is not None and parsed.get("id") == expected_id:
                return parsed, []
            candidates.append(parsed)
    elif isinstance(parsed, list):
        for item in parsed:
            if _is_jsonrpc_response(item):
                if expected_id is not None and item.get("id") == expected_id:
                    return item, []
                candidates.append(item)
    return None, candidates


def generate_pkce_pair() -> tuple[str, str]:
    """Generate RFC 7636 PKCE `(verifier, S256_challenge)`."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def parse_sse_jsonrpc_response(raw_text: str, expected_id: int | str | None) -> dict[str, Any]:
    """Parse `text/event-stream` payload and extract the JSON-RPC response matching `expected_id`."""
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = normalized.split("\n\n")
    parsed_events: list[dict[str, Any]] = []

    for block in blocks:
        data_lines: list[str] = []
        for line in block.split("\n"):
            stripped = line.strip()
            if not stripped or stripped.startswith(":"):
                continue
            if line.startswith("data:"):
                payload_line = line[5:]
                if payload_line.startswith(" "):
                    payload_line = payload_line[1:]
                data_lines.append(payload_line)
        if not data_lines:
            continue
        joined = "\n".join(data_lines).strip()
        if not joined or joined == "[DONE]":
            continue
        try:
            obj = json.loads(joined)
        except json.JSONDecodeError:
            continue
        matched, cands = _match_jsonrpc_response_in_parsed(obj, expected_id)
        if matched is not None:
            return matched
        parsed_events.extend(cands)

    # Fallback: check line-by-line `data:` if the server omitted blank lines between SSE frames.
    for line in normalized.split("\n"):
        if line.startswith("data:"):
            candidate = line[5:].strip()
            if not candidate or candidate == "[DONE]":
                continue
            try:
                obj = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            matched, cands = _match_jsonrpc_response_in_parsed(obj, expected_id)
            if matched is not None:
                return matched
            for c in cands:
                if c not in parsed_events:
                    parsed_events.append(c)

    for obj in parsed_events:
        if _is_jsonrpc_response(obj):
            if expected_id is None or obj.get("id") in (expected_id, None):
                return obj

    raise LibraryMCPError("SSE stream ended without a matching JSON-RPC response object.")


def _try_parse_json(text: str) -> Any:
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


_QUOTED_SPAN_RE = re.compile(r'"(?:\\.|[^"\\])*"|\u201c[^\u201c\u201d]*\u201d')
_ADVICE_SENTENCE_RE = re.compile(
    r"(?:^|[.!?]\s+)(?:consider|try|please|check|ensure|make\s+sure|verify|tip|hint|suggestion)\b[^.!?\n]*[.!?]?",
    re.IGNORECASE,
)
_PASSAGE_LINE_PREFIX_RE = re.compile(
    r"^\s*(?:quote|passage|excerpt|text|context|document|source|query)\s*:",
    re.IGNORECASE,
)
_VERDICT_LINE_RE = re.compile(
    r"^\s*(?:(?:verdict|status|result|match(?:\s+type)?)\s*[:=\-]\s*)?"
    r"(?:[\[\(\u2713\u2714\u2717\u2718*-]+\s*)?"
    r"("
    r"not[\s_]+found"
    r"|no[\s_]+(?:(?:exact|verbatim|near|approximate|partial|fuzzy|close|closest)[\s_]+)?match(?:\s+found)?"
    r"|not[\s_]+(?:an?[\s_]+)?(?:exact|verbatim|near|approximate|partial|fuzzy|close)(?:[\s_]+match)?"
    r"|not[\s_]+verified|unverified|unmatched"
    r"|exact(?:[\s_]+match)?|verified(?:\s+exact)?|verbatim(?:\s+match)?"
    r"|(?:near|approximate|partial|fuzzy|close|closest|inexact)(?:[\s_]+match)?"
    r")\b",
    re.IGNORECASE,
)
_NEGATED_VERDICT_RE = re.compile(
    r"\b(?:"
    r"(?:no|neither)\s+(?:exact|verbatim|near|approximate|partial|fuzzy|close|closest|matching)"
    r"(?:\s+(?:(?:or|nor|/)\s+)?(?:exact|verbatim|near|approximate|partial|fuzzy|close|closest|matching))*"
    r"(?:\s+(?:match(?:es)?|quote(?:s)?|passage(?:s)?|hit(?:s)?|result(?:s)?))?"
    r"(?:\s+(?:(?:was|were|is|are)\s+)?found)?"
    r"|(?:no|none|nothing|zero|0)\s+(?:(?:matching|exact|verbatim)\s+)?"
    r"(?:match(?:es)?|quote(?:s)?|passage(?:s)?|occurrence(?:s)?|result(?:s)?|hit(?:s)?)"
    r"(?:\s+(?:(?:was|were|is|are)\s+)?found)?"
    r"|(?:none|nothing|zero|0)\s+(?:(?:was|were|is|are)\s+)?(?:found|matched)"
    r"|not\s+(?:an?\s+)?(?:exact|verbatim|near|approximate|partial|fuzzy|close)(?:\s+match(?:es)?)?"
    r"|nowhere\s+near"
    r"|(?:(?:exact|verbatim|near|approximate|partial|fuzzy|close)\s+)?(?:(?:match|quote|passage)\s+)?"
    r"(?:(?:was|were|is|are|could|can)\s+)?not\s+(?:be\s+)?(?:found|verified|matched|located)(?:\s+(?:exact(?:ly)?|verbatim))?"
    r"|(?:(?:exact|verbatim)\s+(?:match\s+)?|verification\s+)failed"
    r"|failed\s+verification"
    r"|(?:not|never)\s+(?:been\s+)?(?:verified|matched|found)(?:\s+(?:exact(?:ly)?|verbatim))?"
    r"|unverified|unmatched"
    r"|(?:could\s+not|couldn't|cannot|can't|can\s+not|did\s+not|didn't|does\s+not|doesn't|unable\s+to|failed\s+to)"
    r"\s+(?:be\s+)?(?:verif(?:y|ied)|find|found|match(?:ed)?|locate(?:d)?)(?:\s+(?:exact(?:ly)?|verbatim))?"
    r")\b",
    re.IGNORECASE,
)
_NEGATED_EXACT_ONLY_RE = re.compile(
    r"\b(?:no\s+(?:exact|verbatim)\b|not\s+(?:an?\s+)?(?:exact|verbatim)\b|(?:exact|verbatim)(?:\s+match)?\s+(?:(?:was|is|could|can)\s+)?not\b)",
    re.IGNORECASE,
)
_PRINTED_PAGE_RE = re.compile(
    r"\bprinted(?:"
    r"(?:\s+pages?|\s+pp?\.?)?\s*[:#]?\s*([0-9]+(?:\s*[\-\u2013]\s*[0-9]+)?)"
    r"|\s+(?:pages?|pp?\.?)\s*[:#]?\s*([ivxlcdm]+)"
    r")\b",
    re.IGNORECASE,
)
_GENERIC_PAGE_RE = re.compile(
    r"\b(?:pdf\s+)?(?:pages?|pp?\.)\s*[:#]?\s*([0-9]+(?:\s*[\-\u2013]\s*[0-9]+)?)\b",
    re.IGNORECASE,
)


def _classify_verdict_fragment(fragment: str) -> str | None:
    seg = " ".join(fragment.lower().replace("_", " ").split())
    if not seg:
        return None

    # Strip trailing remediation/advice sentences ("Consider checking exact spelling.", "Try a shorter partial quote.")
    # when an explicit negation precedes them.
    if _NEGATED_VERDICT_RE.search(seg):
        seg = _ADVICE_SENTENCE_RE.sub(" ", seg)
        seg = " ".join(seg.split())

    has_negation = bool(_NEGATED_VERDICT_RE.search(seg))
    cleaned = _NEGATED_VERDICT_RE.sub(" ", seg) if has_negation else seg

    # If the fragment contains a total negation (not merely negated-exact-only) without an explicit
    # positive match phrase in the remaining text, classify directly as not_found.
    if has_negation and not _NEGATED_EXACT_ONLY_RE.search(seg):
        if not re.search(
            r"\b(?:near\s+match|approximate\s+match|partial\s+match|fuzzy\s+match|(?:close|closest|inexact)\s+match|exact\s+match|verbatim\s+match)\b",
            cleaned,
        ):
            return "not_found"

    if re.search(r"\b(?:exact\s+match|verbatim)\b", cleaned):
        return "exact"
    if re.search(
        r"\b(?:near\s+match|approximate|partial|fuzzy|(?:close|closest|inexact)\s+match)\b",
        cleaned,
    ):
        return "near"
    if re.search(r"\bnear\b", cleaned):
        return "near"
    if re.search(r"\b(?:exact|verified)\b", cleaned):
        return "exact"
    if has_negation:
        return "not_found"
    return None


def _strip_nested_quotes(text: str) -> str:
    """Iteratively strip quoted spans (including nested curly/straight quotes)."""
    prev = text
    for _ in range(4):
        nxt = _QUOTED_SPAN_RE.sub(" ", prev)
        if nxt == prev:
            break
        prev = nxt
    return prev


def _interpret_plain_text_verify_quote(raw_text: str, quote: str) -> tuple[str, str]:
    """Extract `(match_type, page_info)` from plain-text `verify_quote` output without echoed-quote poisoning."""
    if not raw_text:
        return "not_found", ""

    clean_quote = " ".join((quote or "").split()).strip()
    nonempty_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    match_type: str | None = None
    negated_exact_pending_near = False

    # 1. Check explicit verdict headers at the start of the first line or any labeled Verdict/Status line.
    for idx, ln in enumerate(nonempty_lines):
        if _PASSAGE_LINE_PREFIX_RE.match(ln):
            continue
        unquoted_head = re.split(r'["\u201c]', ln, maxsplit=1)[0]
        if clean_quote:
            unquoted_head = re.sub(re.escape(clean_quote), " ", unquoted_head, flags=re.IGNORECASE)
        is_labeled_header = bool(
            re.match(r"^\s*(?:verdict|status|result|match)\b", unquoted_head, re.IGNORECASE)
        )
        if idx == 0 or is_labeled_header or negated_exact_pending_near:
            if _VERDICT_LINE_RE.match(unquoted_head):
                line_verdict = _classify_verdict_fragment(unquoted_head)
                if negated_exact_pending_near:
                    if line_verdict == "near":
                        match_type = "near"
                        break
                    continue
                if line_verdict in ("exact", "near"):
                    match_type = line_verdict
                    break
                if line_verdict == "not_found":
                    match_type = "not_found"
                    if _NEGATED_EXACT_ONLY_RE.search(unquoted_head):
                        negated_exact_pending_near = True
                    else:
                        break

    # 2. Check prefix before colon on the first line (e.g. `Quote verified exact on p. 86: ...`).
    if match_type is None and nonempty_lines:
        first_head = re.split(r'["\u201c]', nonempty_lines[0], maxsplit=1)[0]
        if ":" in first_head:
            colon_prefix = first_head.split(":", 1)[0].strip()
            if colon_prefix.lower() not in (
                "quote",
                "passage",
                "excerpt",
                "text",
                "context",
                "document",
                "source",
                "query",
            ):
                match_type = _classify_verdict_fragment(colon_prefix)
                if (
                    match_type == "not_found"
                    and _NEGATED_EXACT_ONLY_RE.search(colon_prefix)
                    and _classify_verdict_fragment(first_head) == "near"
                ):
                    match_type = "near"

    # 3. Strip all quoted passages and the echoed input quote before scanning remaining prose.
    unquoted = _strip_nested_quotes(raw_text)
    if clean_quote:
        unquoted = re.sub(re.escape(clean_quote), " ", unquoted, flags=re.IGNORECASE)

    if match_type is None:
        match_type = _classify_verdict_fragment(unquoted)
    if match_type is None:
        if re.search(r"\b(?:found|matched|match)\b", unquoted, re.IGNORECASE):
            match_type = "exact"
        else:
            match_type = "not_found"

    page_info = ""
    if match_type in ("exact", "near"):
        positive_unquoted = re.sub(
            r"\b(?:no\s+(?:exact|verbatim)\s+match|not\s+(?:an?\s+)?(?:exact|verbatim)(?:\s+match)?)\b(?:[^;.\n]|\bpp?\.)*",
            " ",
            unquoted,
            flags=re.IGNORECASE,
        )
        for candidate_text in (positive_unquoted, unquoted):
            m_printed = _PRINTED_PAGE_RE.search(candidate_text)
            if m_printed:
                pg = m_printed.group(1) or m_printed.group(2) or ""
                if pg:
                    page_info = re.sub(r"\s+", "", pg)
                    break
            m_generic = _GENERIC_PAGE_RE.search(candidate_text)
            if m_generic:
                page_info = re.sub(r"\s+", "", m_generic.group(1))
                break

    return match_type, page_info


def _parse_similarity_ratio(raw_sim: Any) -> float:
    """Normalize similarity ratio into [0.0, 1.0], handling percent scale (e.g. 89 or '89%')."""
    if isinstance(raw_sim, bool) or raw_sim is None:
        return 1.0
    if isinstance(raw_sim, (int, float)):
        val = float(raw_sim)
        return val / 100.0 if val > 1.0 else val
    if isinstance(raw_sim, str):
        s = raw_sim.strip()
        is_pct = s.endswith("%")
        if is_pct:
            s = s[:-1].strip()
        try:
            val = float(s)
        except ValueError:
            return 1.0
        if is_pct or val > 1.0:
            return val / 100.0
        return val
    return 1.0


def _interpret_verify_quote_dict(parsed: dict[str, Any]) -> tuple[str, str]:
    match_type = "not_found"
    str_status = ""
    for key in ("match_type", "status", "verdict", "match"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            str_status = val.strip().lower()
            break

    sim_val = _parse_similarity_ratio(parsed.get("similarity"))
    if str_status in ("exact", "exact_match", "verified", "verbatim"):
        match_type = "exact"
    elif str_status in ("near", "near_match", "approximate", "fuzzy", "partial", "close"):
        match_type = "near"
    elif str_status in ("found", "matched", "match"):
        match_type = "near" if sim_val < 0.999 else "exact"
    elif str_status in ("not_exact", "inexact"):
        if parsed.get("near") is True or parsed.get("near_match") is True:
            match_type = "near"
        elif parsed.get("found") is True or parsed.get("matched") is True or parsed.get("match") is True:
            match_type = "near"
        else:
            match_type = "not_found"
    elif str_status in ("not_found", "none", "no_match", "missing", "false", "unverified"):
        if parsed.get("near") is True or parsed.get("near_match") is True:
            match_type = "near"
        else:
            match_type = "not_found"
    elif str_status and _classify_verdict_fragment(str_status) is not None:
        classified = _classify_verdict_fragment(str_status) or "not_found"
        if (
            classified == "not_found"
            and _NEGATED_EXACT_ONLY_RE.search(str_status.replace("_", " "))
            and (parsed.get("near") is True or parsed.get("near_match") is True)
        ):
            match_type = "near"
        else:
            match_type = classified
    elif parsed.get("exact") is True or parsed.get("exact_match") is True:
        match_type = "exact"
    elif parsed.get("near") is True or parsed.get("near_match") is True:
        match_type = "near"
    elif (
        parsed.get("verified") is True
        or parsed.get("found") is True
        or parsed.get("matched") is True
        or parsed.get("match") is True
    ):
        match_type = "near" if sim_val < 0.999 else "exact"

    page_info = ""
    if match_type in ("exact", "near"):
        raw_page = parsed.get("printed_page") or parsed.get("page") or parsed.get("locator")
        if raw_page is not None and not isinstance(raw_page, bool) and str(raw_page).strip():
            page_info = str(raw_page).strip()
    return match_type, page_info


def interpret_verify_quote_result(
    *,
    quote: str,
    doc_id: str,
    doc_title: str,
    tool_output: dict[str, Any],
) -> dict[str, Any]:
    """Normalize `verify_quote` MCP output into `{quote, doc_id, doc_title, match_type, page, detail}`."""
    raw_text = str(tool_output.get("text") or "").strip()
    parsed = tool_output.get("parsed")
    match_type = "not_found"
    page_info = ""

    if isinstance(parsed, dict):
        match_type, page_info = _interpret_verify_quote_dict(parsed)
    elif isinstance(parsed, list):
        rank = {"exact": 3, "near": 2, "not_found": 1}
        best_mt = "not_found"
        best_pg = ""
        for item in parsed:
            if not isinstance(item, dict):
                continue
            mt, pg = _interpret_verify_quote_dict(item)
            if rank.get(mt, 0) > rank.get(best_mt, 0) or (mt == best_mt and not best_pg and pg):
                best_mt = mt
                best_pg = pg
        match_type, page_info = best_mt, best_pg
    else:
        match_type, page_info = _interpret_plain_text_verify_quote(raw_text, quote)

    return {
        "quote": quote,
        "doc_id": doc_id,
        "doc_title": doc_title,
        "match_type": match_type,
        "page": page_info,
        "detail": raw_text,
    }


class LibraryMCPClient:
    """Thread-safe OAuth 2.1 + PKCE + Streamable HTTP MCP client for PDF Library."""

    def __init__(self, config: "ConfigStore", timeout_seconds: float = 30.0) -> None:
        self._config = config
        self.timeout_seconds = timeout_seconds
        self._lock = threading.RLock()  # Serializes OAuth refresh/login & MCP session init only
        self._state_lock = threading.Lock()  # Short lock for MCP session state (never held over HTTP)
        self._no_redirect_opener = urllib.request.build_opener(_NoRedirectHandler())
        self._id_counter = itertools.count(1)
        self._mcp_session_id: str | None = None
        self._mcp_session_base_url: str | None = None
        self._mcp_initialized = False

    def is_configured(self) -> bool:
        creds = self._config.get_library_credentials()
        base_url = creds["library_url"]
        if not base_url:
            return False
        if creds["library_bearer_token"] or creds["library_password"]:
            return True
        session = creds["oauth_session"]
        return bool(session.get("access_token") or session.get("refresh_token"))

    def reset_mcp_session(self) -> None:
        with self._state_lock:
            self._mcp_session_id = None
            self._mcp_session_base_url = None
            self._mcp_initialized = False

    def _scrub(self, text: str, *extra_secrets: str) -> str:
        cleaned = self._config.redact_all_secrets(text)
        for sec in extra_secrets:
            if sec:
                cleaned = redact_secret(cleaned, sec)
        return cleaned

    # ------------------------------------------------------------------
    # OAuth 2.1 Discovery, Dynamic Registration, PKCE Login & Refresh
    # ------------------------------------------------------------------

    def _discover_metadata(self, base_url: str) -> dict[str, str]:
        _assert_http_endpoint(base_url, label="base")
        meta_url = f"{base_url}/.well-known/oauth-authorization-server"
        req = urllib.request.Request(
            meta_url,
            headers={"Accept": "application/json"},
            method="GET",
        )
        try:
            with self._no_redirect_opener.open(req, timeout=self.timeout_seconds) as resp:
                if resp.getcode() != 200:
                    raise LibraryAuthError(
                        self._scrub(f"OAuth metadata discovery returned unexpected HTTP {resp.getcode()}."),
                        status_code=502,
                    )
                data = json.loads(_read_bounded(resp, MAX_OAUTH_RESPONSE_BYTES).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise LibraryAuthError(
                self._scrub(f"OAuth metadata discovery failed at {meta_url} (HTTP {code})."),
                status_code=502,
            ) from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            raise LibraryAuthError(
                self._scrub(f"Could not fetch OAuth metadata from {meta_url}: {exc}"),
                status_code=502,
            ) from exc

        if not isinstance(data, dict):
            raise LibraryAuthError("OAuth authorization server metadata must be a JSON object.", status_code=502)

        reg_ep = str(data.get("registration_endpoint") or "").strip()
        auth_ep = str(data.get("authorization_endpoint") or "").strip()
        tok_ep = str(data.get("token_endpoint") or "").strip()
        if not (reg_ep and auth_ep and tok_ep):
            raise LibraryAuthError(
                "OAuth metadata missing registration_endpoint, authorization_endpoint, or token_endpoint.",
                status_code=502,
            )
        resolved = {
            "registration_endpoint": urllib.parse.urljoin(f"{base_url}/", reg_ep),
            "authorization_endpoint": urllib.parse.urljoin(f"{base_url}/", auth_ep),
            "token_endpoint": urllib.parse.urljoin(f"{base_url}/", tok_ep),
        }
        for k, ep_url in resolved.items():
            _assert_http_endpoint(ep_url, label=k)
        return resolved

    def _register_client(
        self,
        base_url: str,
        registration_endpoint: str,
        *,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        _assert_http_endpoint(registration_endpoint, label="registration_endpoint")
        payload = {
            "client_name": "Gloss",
            "redirect_uris": [OAUTH_REDIRECT_URI],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }
        req = urllib.request.Request(
            registration_endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with self._no_redirect_opener.open(req, timeout=self.timeout_seconds) as resp:
                if resp.getcode() not in (200, 201):
                    raise LibraryAuthError(
                        f"Dynamic client registration returned unexpected status {resp.getcode()}.",
                        status_code=502,
                    )
                reg_data = json.loads(_read_bounded(resp, MAX_OAUTH_RESPONSE_BYTES).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise LibraryAuthError(
                self._scrub(f"Dynamic client registration failed (HTTP {code})."),
                status_code=502,
            ) from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            raise LibraryAuthError(
                self._scrub(f"Dynamic client registration error: {exc}"),
                status_code=502,
            ) from exc

        if not isinstance(reg_data, dict):
            raise LibraryAuthError("Dynamic client registration response must be a JSON object.", status_code=502)

        client_id = str(reg_data.get("client_id") or "").strip()
        if not client_id:
            raise LibraryAuthError("Dynamic client registration did not return a client_id.", status_code=502)
        client_secret = str(reg_data.get("client_secret") or "").strip()
        patch: dict[str, Any] = {
            "client_id": client_id,
            "client_secret": client_secret or None,
        }
        self._config.update_oauth_session(base_url, patch, expected_epoch=expected_epoch)
        return {"client_id": client_id, "client_secret": client_secret}

    def _authenticate_with_pkce_unlocked(
        self,
        base_url: str,
        password: str,
        *,
        expected_epoch: int | None = None,
    ) -> str:
        if not password:
            raise LibraryConfigError("PDF Library password is not configured in Settings.")

        creds = self._config.get_library_credentials()
        if expected_epoch is None:
            expected_epoch = creds.get("creds_epoch")
        session = dict(creds["oauth_session"])

        metadata = self._discover_metadata(base_url)
        self._config.update_oauth_session(base_url, metadata, expected_epoch=expected_epoch)

        client_id = str(session.get("client_id") or "").strip()
        client_secret = str(session.get("client_secret") or "").strip()
        if not client_id:
            reg = self._register_client(
                base_url,
                metadata["registration_endpoint"],
                expected_epoch=expected_epoch,
            )
            client_id = reg["client_id"]
            client_secret = str(reg.get("client_secret") or "")

        return self._execute_pkce_flow_unlocked(
            base_url=base_url,
            metadata=metadata,
            client_id=client_id,
            client_secret=client_secret,
            password=password,
            allow_reregister=True,
            expected_epoch=expected_epoch,
        )

    def _execute_pkce_flow_unlocked(
        self,
        *,
        base_url: str,
        metadata: dict[str, str],
        client_id: str,
        client_secret: str,
        password: str,
        allow_reregister: bool,
        expected_epoch: int | None = None,
    ) -> str:
        verifier, challenge = generate_pkce_pair()
        state = secrets.token_urlsafe(24)
        resource = f"{base_url}/mcp"

        cookie_jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            urllib.request.HTTPCookieProcessor(cookie_jar),
        )

        auth_query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": OAUTH_REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "resource": resource,
            }
        )
        sep = "&" if "?" in metadata["authorization_endpoint"] else "?"
        authorize_url = f"{metadata['authorization_endpoint']}{sep}{auth_query}"
        _assert_http_endpoint(authorize_url, label="authorization_endpoint")

        auth_req = urllib.request.Request(authorize_url, method="GET")
        try:
            with opener.open(auth_req, timeout=self.timeout_seconds) as resp:
                auth_status = resp.getcode()
                auth_location = resp.headers.get("Location") or ""
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (400, 401) and allow_reregister:
                # Server may have restarted and dropped dynamic client registrations; re-register once.
                reg = self._register_client(
                    base_url,
                    metadata["registration_endpoint"],
                    expected_epoch=expected_epoch,
                )
                return self._execute_pkce_flow_unlocked(
                    base_url=base_url,
                    metadata=metadata,
                    client_id=reg["client_id"],
                    client_secret=str(reg.get("client_secret") or ""),
                    password=password,
                    allow_reregister=False,
                    expected_epoch=expected_epoch,
                )
            raise LibraryAuthError(
                self._scrub(f"OAuth /authorize request failed (HTTP {code}).", password, client_secret),
                status_code=502,
            ) from exc
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            raise LibraryAuthError(
                self._scrub(
                    f"Could not reach OAuth /authorize endpoint: {exc}",
                    password,
                    client_secret,
                ),
                status_code=502,
            ) from exc

        if auth_status not in (301, 302, 303, 307, 308) or not auth_location:
            raise LibraryAuthError(
                f"Expected 302 redirect from /authorize to /login, got HTTP {auth_status}.",
                status_code=502,
            )

        resolved_login = urllib.parse.urljoin(metadata["authorization_endpoint"], auth_location)
        _assert_http_endpoint(resolved_login, label="login redirect")
        auth_scheme, auth_hostport = _url_origin(metadata["authorization_endpoint"])
        base_scheme, base_hostport = _url_origin(base_url)
        login_scheme, login_hostport = _url_origin(resolved_login)
        allowed_origins = {(auth_scheme, auth_hostport), (base_scheme, base_hostport)}
        if (login_scheme, login_hostport) not in allowed_origins or (
            auth_scheme == "https" and login_scheme != "https"
        ):
            raise LibraryAuthError(
                "OAuth /authorize redirect pointed to an untrusted origin or insecure scheme.",
                status_code=502,
            )

        parsed_login = urllib.parse.urlsplit(resolved_login)
        login_qs = urllib.parse.parse_qs(parsed_login.query)
        txn_list = login_qs.get("txn")
        if not txn_list or not txn_list[0]:
            raise LibraryAuthError("OAuth /authorize redirect did not include a 'txn' transaction parameter.", status_code=502)
        txn = txn_list[0]

        login_post_url = urllib.parse.urlunsplit(
            (parsed_login.scheme, parsed_login.netloc, parsed_login.path or "/login", "", "")
        )
        login_form = urllib.parse.urlencode({"txn": txn, "password": password}).encode("utf-8")
        login_req = urllib.request.Request(
            login_post_url,
            data=login_form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with opener.open(login_req, timeout=self.timeout_seconds) as resp:
                login_status = resp.getcode()
                callback_location = resp.headers.get("Location") or ""
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 401:
                raise LibraryAuthError(
                    "PDF Library rejected the password (HTTP 401 Unauthorized).",
                    status_code=401,
                ) from exc
            if code == 429:
                raise LibraryAuthError(
                    "PDF Library login is rate-limited / throttled (HTTP 429 Too Many Requests).",
                    status_code=429,
                ) from exc
            raise LibraryAuthError(
                f"PDF Library /login failed (HTTP {code}).",
                status_code=502,
            ) from exc
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            raise LibraryAuthError(
                self._scrub(
                    f"Could not submit PDF Library /login: {exc}",
                    password,
                    client_secret,
                ),
                status_code=502,
            ) from exc

        if login_status not in (301, 302, 303, 307, 308) or not callback_location:
            raise LibraryAuthError(
                f"Expected 302 redirect from /login to callback URI, got HTTP {login_status} (verify library password).",
                status_code=401 if login_status == 200 else 502,
            )

        parsed_cb = urllib.parse.urlsplit(callback_location)
        expected_cb = urllib.parse.urlsplit(OAUTH_REDIRECT_URI)
        if (
            (parsed_cb.scheme or "").lower() != expected_cb.scheme
            or (parsed_cb.netloc or "").lower() != expected_cb.netloc
            or parsed_cb.path != expected_cb.path
        ):
            raise LibraryAuthError(
                "OAuth /login callback URI did not match expected redirect_uri.",
                status_code=401,
            )

        cb_qs = urllib.parse.parse_qs(parsed_cb.query)
        if "error" in cb_qs:
            err_code = cb_qs["error"][0]
            raise LibraryAuthError(
                self._scrub(f"OAuth authorization error: {err_code}", password, client_secret),
                status_code=401,
            )

        returned_state = (cb_qs.get("state") or [""])[0]
        if not returned_state or not hmac.compare_digest(returned_state, state):
            raise LibraryAuthError("OAuth state mismatch on /login callback.", status_code=401)

        code = (cb_qs.get("code") or [""])[0]
        if not code:
            raise LibraryAuthError("OAuth /login callback did not include an authorization code.", status_code=502)

        token_params: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": OAUTH_REDIRECT_URI,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": resource,
        }
        if client_secret:
            token_params["client_secret"] = client_secret

        token_data = self._post_token_endpoint_unlocked(metadata["token_endpoint"], token_params)
        return self._persist_token_response_unlocked(
            base_url,
            token_data,
            fallback_refresh="",
            expected_epoch=expected_epoch,
        )

    def _refresh_tokens_unlocked(
        self,
        *,
        base_url: str,
        session: dict[str, Any],
        password: str,
        expected_epoch: int | None = None,
    ) -> str:
        refresh_token = str(session.get("refresh_token") or "").strip()
        client_id = str(session.get("client_id") or "").strip()
        token_endpoint = str(session.get("token_endpoint") or "").strip()
        if not token_endpoint:
            metadata = self._discover_metadata(base_url)
            self._config.update_oauth_session(base_url, metadata, expected_epoch=expected_epoch)
            token_endpoint = metadata["token_endpoint"]

        if not (refresh_token and client_id):
            if password:
                return self._authenticate_with_pkce_unlocked(
                    base_url,
                    password,
                    expected_epoch=expected_epoch,
                )
            raise LibraryAuthError("No valid OAuth refresh token or password available.", status_code=401)

        params: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
            "resource": f"{base_url}/mcp",
        }
        client_secret = str(session.get("client_secret") or "").strip()
        if client_secret:
            params["client_secret"] = client_secret

        try:
            token_data = self._post_token_endpoint_unlocked(token_endpoint, params)
            return self._persist_token_response_unlocked(
                base_url,
                token_data,
                fallback_refresh=refresh_token,
                expected_epoch=expected_epoch,
            )
        except LibraryAuthError as exc:
            # Only wipe stored refresh tokens on genuine grant rejection (400/401),
            # never on transient timeouts / 429 / 5xx server outages!
            if exc.status_code not in (400, 401):
                raise
            self._config.update_oauth_session(
                base_url,
                {"access_token": None, "refresh_token": None, "expires_at": None, "expires_in": None},
                expected_epoch=expected_epoch,
            )
            self.reset_mcp_session()
            if password:
                return self._authenticate_with_pkce_unlocked(
                    base_url,
                    password,
                    expected_epoch=expected_epoch,
                )
            raise

    def _post_token_endpoint_unlocked(
        self,
        token_endpoint: str,
        form_params: dict[str, str],
    ) -> dict[str, Any]:
        _assert_http_endpoint(token_endpoint, label="token_endpoint")
        encoded = urllib.parse.urlencode(form_params).encode("utf-8")
        req = urllib.request.Request(
            token_endpoint,
            data=encoded,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with self._no_redirect_opener.open(req, timeout=self.timeout_seconds) as resp:
                if resp.getcode() not in (200, 201):
                    raise LibraryAuthError(
                        self._scrub(
                            f"OAuth token exchange returned unexpected HTTP {resp.getcode()}.",
                            form_params.get("refresh_token", ""),
                            form_params.get("client_secret", ""),
                            form_params.get("code_verifier", ""),
                        ),
                        status_code=502,
                    )
                data = json.loads(_read_bounded(resp, MAX_OAUTH_RESPONSE_BYTES).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise LibraryAuthError(
                self._scrub(
                    f"OAuth token exchange failed (HTTP {code}).",
                    form_params.get("refresh_token", ""),
                    form_params.get("client_secret", ""),
                    form_params.get("code_verifier", ""),
                ),
                status_code=401 if code in (400, 401) else (429 if code == 429 else 502),
            ) from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            raise LibraryAuthError(
                self._scrub(
                    f"OAuth token request failed: {exc}",
                    form_params.get("refresh_token", ""),
                    form_params.get("client_secret", ""),
                    form_params.get("code_verifier", ""),
                ),
                status_code=502,
            ) from exc

        if not isinstance(data, dict) or not str(data.get("access_token") or "").strip():
            raise LibraryAuthError("OAuth token endpoint did not return an access_token.", status_code=502)
        return data

    def _persist_token_response_unlocked(
        self,
        base_url: str,
        token_data: dict[str, Any],
        *,
        fallback_refresh: str,
        expected_epoch: int | None = None,
    ) -> str:
        access_token = str(token_data["access_token"]).strip()
        new_refresh = str(token_data.get("refresh_token") or fallback_refresh or "").strip()
        raw_expires_in = token_data.get("expires_in")
        expires_in = (
            float(raw_expires_in)
            if not isinstance(raw_expires_in, bool) and isinstance(raw_expires_in, (int, float))
            else 3600.0
        )
        expires_at = time.time() + max(0.0, expires_in)

        self._config.update_oauth_session(
            base_url,
            {
                "access_token": access_token,
                "refresh_token": new_refresh or None,
                "expires_in": expires_in,
                "expires_at": expires_at,
                "token_type": str(token_data.get("token_type") or "Bearer"),
            },
            expected_epoch=expected_epoch,
        )
        self.reset_mcp_session()
        return access_token

    def get_valid_access_token(
        self,
        *,
        force_refresh: bool = False,
        failed_token: str | None = None,
    ) -> tuple[str, str, bool]:
        """Return `(base_url, bearer_access_token, using_static_override)`."""
        with self._lock:
            creds = self._config.get_library_credentials()
            creds_epoch = creds.get("creds_epoch")
            base_url = normalize_library_url(creds["library_url"])
            if not base_url:
                raise LibraryConfigError("PDF Library URL is not configured in Settings.")
            _assert_http_endpoint(base_url, label="library_url")

            static_bearer = creds["library_bearer_token"]
            if static_bearer:
                return base_url, static_bearer, True

            session = creds["oauth_session"]
            password = creds["library_password"]
            access_token = str(session.get("access_token") or "").strip()
            raw_exp = session.get("expires_at")
            expires_at = (
                float(raw_exp)
                if not isinstance(raw_exp, bool) and isinstance(raw_exp, (int, float))
                else 0.0
            )
            raw_exp_in = session.get("expires_in")
            expires_in = (
                float(raw_exp_in)
                if not isinstance(raw_exp_in, bool) and isinstance(raw_exp_in, (int, float))
                else 3600.0
            )
            margin = min(60.0, max(0.0, expires_in * 0.2))
            now = time.time()
            token_is_fresh = bool(access_token and (expires_at <= 0.0 or now < (expires_at - margin)))

            # Avoid double-rotation if a peer thread already refreshed `failed_token`.
            if force_refresh and failed_token and token_is_fresh and access_token != failed_token:
                return base_url, access_token, False

            if not force_refresh and token_is_fresh:
                return base_url, access_token, False

            if session.get("refresh_token"):
                refreshed = self._refresh_tokens_unlocked(
                    base_url=base_url,
                    session=session,
                    password=password,
                    expected_epoch=creds_epoch,
                )
                return base_url, refreshed, False

            if password:
                fresh = self._authenticate_with_pkce_unlocked(
                    base_url,
                    password,
                    expected_epoch=creds_epoch,
                )
                return base_url, fresh, False

            raise LibraryConfigError(
                "Configure a PDF Library password or Bearer token override in Settings."
            )

    # ------------------------------------------------------------------
    # Streamable HTTP MCP Session & Tool Execution (`POST {BASE}/mcp`)
    # ------------------------------------------------------------------

    def _send_mcp_post_unlocked(
        self,
        *,
        base_url: str,
        access_token: str,
        payload: dict[str, Any],
        session_id: str | None,
    ) -> tuple[int, dict[str, str], bytes]:
        _assert_http_endpoint(base_url, label="MCP")
        mcp_url = f"{base_url}/mcp"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id

        expected_id = payload.get("id")
        req = urllib.request.Request(
            mcp_url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with self._no_redirect_opener.open(req, timeout=self.timeout_seconds) as resp:
                status = resp.getcode()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                ct = (resp_headers.get("content-type") or "").lower()
                if "text/event-stream" in ct and expected_id is not None:
                    # Read SSE incrementally and stop as soon as the matching JSON-RPC response arrives.
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        line = resp.readline(min(65536, MAX_MCP_RESPONSE_BYTES - total + 1))
                        if not line:
                            break
                        total += len(line)
                        if total > MAX_MCP_RESPONSE_BYTES:
                            raise LibraryMCPError("PDF Library MCP SSE stream exceeded size limit.")
                        chunks.append(line)
                        if line in (b"\n", b"\r\n"):
                            so_far = b"".join(chunks).decode("utf-8", errors="replace")
                            try:
                                parse_sse_jsonrpc_response(so_far, expected_id)
                                break
                            except LibraryMCPError:
                                continue
                    return status, resp_headers, b"".join(chunks)
                return status, resp_headers, _read_bounded(resp, MAX_MCP_RESPONSE_BYTES)
        except urllib.error.HTTPError as exc:
            err_body = b""
            try:
                err_body = exc.read(65536)
            except Exception:
                pass
            finally:
                resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
                code = exc.code
                exc.close()
            return code, resp_headers, err_body
        except urllib.error.URLError as exc:
            safe_reason = self._scrub(str(exc.reason), access_token)
            raise LibraryMCPError(f"Could not reach PDF Library MCP endpoint: {safe_reason}") from exc
        except TimeoutError as exc:
            raise LibraryMCPError("Timed out waiting for PDF Library MCP response.") from exc
        except (http.client.HTTPException, OSError) as exc:
            safe_err = self._scrub(str(exc), access_token)
            raise LibraryMCPError(f"PDF Library MCP connection error: {safe_err}") from exc

    def _decode_mcp_rpc_body(
        self,
        content_type: str,
        raw_body: bytes,
        expected_id: int | str | None,
        *,
        extra_secret: str = "",
    ) -> dict[str, Any]:
        text = raw_body.decode("utf-8", errors="replace").strip()
        if not text:
            raise LibraryMCPError("PDF Library MCP endpoint returned an empty body.")
        ct_lower = (content_type or "").lower()
        if "text/event-stream" in ct_lower or text.startswith("event:") or text.startswith("data:"):
            msg = parse_sse_jsonrpc_response(text, expected_id)
        else:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise LibraryMCPError("PDF Library MCP endpoint returned malformed JSON.") from exc
            if isinstance(parsed, list):
                matched, _ = _match_jsonrpc_response_in_parsed(parsed, expected_id)
                if matched is None:
                    raise LibraryMCPError("JSON-RPC batch response did not contain matching request id.")
                msg = matched
            elif isinstance(parsed, dict):
                if not _is_jsonrpc_response(parsed):
                    raise LibraryMCPError("MCP endpoint returned a non-response JSON-RPC message.")
                msg = parsed
            else:
                raise LibraryMCPError("Unexpected JSON-RPC response structure from MCP server.")

        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            if isinstance(err, dict):
                err_msg = str(err.get("message") or err)
            else:
                err_msg = str(err)
            raise LibraryMCPError(self._scrub(f"MCP JSON-RPC error: {err_msg}", extra_secret))
        return msg

    def _ensure_mcp_session_unlocked(self, base_url: str, access_token: str) -> str | None:
        with self._state_lock:
            if self._mcp_initialized and self._mcp_session_base_url == base_url:
                return self._mcp_session_id

        with self._lock:
            with self._state_lock:
                if self._mcp_initialized and self._mcp_session_base_url == base_url:
                    return self._mcp_session_id

            for attempt in range(2):
                init_id = next(self._id_counter)
                init_payload = {
                    "jsonrpc": "2.0",
                    "id": init_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {
                            "name": "gloss",
                            "version": __version__,
                        },
                    },
                }
                status, headers, body = self._send_mcp_post_unlocked(
                    base_url=base_url,
                    access_token=access_token,
                    payload=init_payload,
                    session_id=None,
                )
                if status == 401:
                    raise LibraryAuthError("PDF Library MCP rejected Bearer token (HTTP 401).", status_code=401)
                if status not in (200, 201, 202):
                    detail = self._scrub(body.decode("utf-8", errors="replace"), access_token)[:300]
                    raise LibraryMCPError(
                        f"MCP initialize failed with HTTP {status}: {detail}".rstrip(": "),
                        status_code=502,
                    )

                self._decode_mcp_rpc_body(
                    headers.get("content-type", ""),
                    body,
                    init_id,
                    extra_secret=access_token,
                )
                session_id = (headers.get("mcp-session-id") or "").strip() or None

                notif_payload = {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                }
                n_status, n_headers, n_body = self._send_mcp_post_unlocked(
                    base_url=base_url,
                    access_token=access_token,
                    payload=notif_payload,
                    session_id=session_id,
                )
                if n_status == 401:
                    raise LibraryAuthError("PDF Library MCP rejected Bearer token (HTTP 401).", status_code=401)
                if n_status in (400, 404) and attempt == 0:
                    continue
                if n_status not in (200, 202, 204):
                    detail = self._scrub(n_body.decode("utf-8", errors="replace"), access_token)[:300]
                    raise LibraryMCPError(
                        f"MCP notifications/initialized failed with HTTP {n_status}: {detail}".rstrip(": "),
                        status_code=502,
                    )
                if not session_id and n_headers.get("mcp-session-id"):
                    session_id = n_headers["mcp-session-id"].strip() or None

                with self._state_lock:
                    self._mcp_session_id = session_id
                    self._mcp_session_base_url = base_url
                    self._mcp_initialized = True
                return session_id
            raise LibraryMCPError("MCP session initialization failed after retry.", status_code=502)

    def connect_and_verify(self, *, force_reauth: bool = False) -> dict[str, Any]:
        """Verify OAuth 2.1 / Bearer credentials, initialize MCP session, and run a test call."""
        with self._lock:
            if force_reauth:
                creds = self._config.get_library_credentials()
                base_url = normalize_library_url(creds["library_url"])
                if base_url and not creds["library_bearer_token"]:
                    self._config.update_oauth_session(
                        base_url,
                        {
                            "client_id": None,
                            "client_secret": None,
                            "access_token": None,
                            "refresh_token": None,
                            "expires_at": None,
                            "expires_in": None,
                        },
                        expected_epoch=creds.get("creds_epoch"),
                    )
                    if creds["library_password"]:
                        self._authenticate_with_pkce_unlocked(
                            base_url,
                            creds["library_password"],
                            expected_epoch=creds.get("creds_epoch"),
                        )
            self.reset_mcp_session()
        preview = self.list_documents(limit=5)
        creds_after = self._config.get_library_credentials()
        with self._state_lock:
            has_sid = bool(self._mcp_session_id)
        return {
            "connected": True,
            "library_url": creds_after["library_url"],
            "session_id_present": has_sid,
            "preview": preview["text"],
        }

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a PDF Library MCP tool with automatic 401 token refresh and 400/404 session re-init.

        Does NOT hold `self._lock` across tool HTTP I/O so Settings saves and concurrent requests never block.
        """
        clean_args = {k: v for k, v in (arguments or {}).items() if v is not None}

        base_url, access_token, static_override = self.get_valid_access_token(force_refresh=False)
        retried_auth = False
        retried_session = False

        while True:
            try:
                session_id = self._ensure_mcp_session_unlocked(base_url, access_token)
            except LibraryAuthError:
                if static_override or retried_auth:
                    raise
                retried_auth = True
                self.reset_mcp_session()
                base_url, access_token, static_override = self.get_valid_access_token(
                    force_refresh=True,
                    failed_token=access_token,
                )
                continue

            req_id = next(self._id_counter)
            rpc_payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": clean_args,
                },
            }
            status, headers, body = self._send_mcp_post_unlocked(
                base_url=base_url,
                access_token=access_token,
                payload=rpc_payload,
                session_id=session_id,
            )

            if status == 401:
                if static_override or retried_auth:
                    raise LibraryAuthError(
                        "PDF Library MCP rejected Bearer token (HTTP 401 Unauthorized).",
                        status_code=401,
                    )
                retried_auth = True
                self.reset_mcp_session()
                base_url, access_token, static_override = self.get_valid_access_token(
                    force_refresh=True,
                    failed_token=access_token,
                )
                continue

            if status in (400, 404) and not retried_session:
                # MCP session expired or invalidated; re-initialize once cleanly.
                retried_session = True
                self.reset_mcp_session()
                continue

            if status not in (200, 201, 202):
                detail = self._scrub(body.decode("utf-8", errors="replace"), access_token)[:400]
                raise LibraryMCPError(
                    f"MCP tools/call '{tool_name}' failed with HTTP {status}: {detail}".rstrip(": "),
                    status_code=502,
                )

            msg = self._decode_mcp_rpc_body(
                headers.get("content-type", ""),
                body,
                req_id,
                extra_secret=access_token,
            )
            result = msg.get("result")
            if not isinstance(result, dict):
                raise LibraryMCPError(f"MCP tool '{tool_name}' returned non-object result.")

            content_items = result.get("content")
            texts: list[str] = []
            if isinstance(content_items, list):
                for item in content_items:
                    if isinstance(item, dict) and isinstance(item.get("text"), str):
                        texts.append(item["text"])
            combined_text = "\n".join(texts) if texts else ""

            if result.get("isError"):
                safe_tool_err = self._scrub(
                    combined_text or f"PDF Library tool '{tool_name}' reported an error.",
                    access_token,
                )
                raise LibraryToolError(
                    safe_tool_err,
                    tool_name=tool_name,
                )

            return {
                "tool": tool_name,
                "text": combined_text,
                "parsed": _try_parse_json(combined_text),
                "content": content_items if isinstance(content_items, list) else [],
            }

    # ------------------------------------------------------------------
    # Supported PDF Library MCP Tools
    # ------------------------------------------------------------------

    def list_documents(
        self,
        query: str = "",
        limit: int = 60,
        offset: int = 0,
        verbose: bool = False,
    ) -> dict[str, Any]:
        return self.call_tool(
            "list_documents",
            {
                "query": query,
                "limit": int(limit),
                "offset": int(offset),
                "verbose": bool(verbose),
            },
        )

    def document_info(self, doc_id: str) -> dict[str, Any]:
        clean_id = (doc_id or "").strip()
        if not clean_id:
            raise LibraryConfigError("doc_id is required.")
        return self.call_tool("document_info", {"doc_id": clean_id})

    def search(
        self,
        query: str,
        doc_id: str | None = None,
        folder: str = "",
        limit: int = 20,
        offset: int = 0,
        by_work: bool = False,
    ) -> dict[str, Any]:
        clean_q = (query or "").strip()
        if not clean_q:
            raise LibraryConfigError("Search query cannot be empty.")
        args: dict[str, Any] = {
            "query": clean_q,
            "folder": folder or "",
            "limit": int(limit),
            "offset": int(offset),
            "by_work": bool(by_work),
        }
        if doc_id is not None and str(doc_id).strip():
            args["doc_id"] = str(doc_id).strip()
        return self.call_tool("search", args)

    def concordance(
        self,
        doc_id: str,
        terms: str,
        context: int = 1,
        limit: int = 40,
        offset: int = 0,
        pages: str = "",
    ) -> dict[str, Any]:
        clean_id = (doc_id or "").strip()
        clean_terms = (terms or "").strip()
        if not clean_id or not clean_terms:
            raise LibraryConfigError("Both doc_id and terms are required for concordance.")
        return self.call_tool(
            "concordance",
            {
                "doc_id": clean_id,
                "terms": clean_terms,
                "context": int(context),
                "limit": int(limit),
                "offset": int(offset),
                "pages": pages or "",
            },
        )

    def read_pages(
        self,
        doc_id: str,
        start_page: int,
        end_page: int | None = None,
        raw: bool = False,
    ) -> dict[str, Any]:
        clean_id = (doc_id or "").strip()
        if not clean_id:
            raise LibraryConfigError("doc_id is required for read_pages.")
        args: dict[str, Any] = {
            "doc_id": clean_id,
            "start_page": int(start_page),
            "raw": bool(raw),
        }
        if end_page is not None:
            args["end_page"] = int(end_page)
        return self.call_tool("read_pages", args)

    def verify_quote(
        self,
        doc_id: str,
        quote: str,
        page: int | None = None,
    ) -> dict[str, Any]:
        clean_id = (doc_id or "").strip()
        clean_quote = (quote or "").strip()
        if not clean_id or not clean_quote:
            raise LibraryConfigError("Both doc_id and quote are required for verify_quote.")
        args: dict[str, Any] = {
            "doc_id": clean_id,
            "quote": clean_quote,
        }
        if page is not None:
            args["page"] = int(page)
        return self.call_tool("verify_quote", args)
