"""Multi-provider BYOK LLM client (`gemini`, `anthropic`, `openai`) using Python stdlib only."""

from __future__ import annotations

import codecs
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Iterator

from .config import PROVIDER_PRESETS, VALID_PROVIDERS, validate_http_url

MAX_LLM_ERROR_BYTES = 64 * 1024  # 64 KiB
MAX_LLM_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_SSE_LINE_CHARS = 2 * 1024 * 1024  # 2 MiB
_OPENAI_NO_TEMP_MODEL_RE = re.compile(r"^(?:o[134](?:$|[-.])|gpt-5)", re.IGNORECASE)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_FENCE_MARKER_RE = re.compile(r"```[^\r\n`]*")
STREAM_FALLBACK_STATUSES: frozenset[int] = frozenset({400, 404, 405, 501})


class LLMError(RuntimeError):
    """Base error for LLM client failures."""

    def __init__(self, message: str, *, status_code: int = 502, code: str = "llm_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class LLMConfigError(LLMError):
    """Raised when provider, model, or API key configuration is missing or invalid."""

    def __init__(self, message: str, *, code: str = "missing_api_key") -> None:
        super().__init__(message, status_code=400, code=code)


class LLMUpstreamError(LLMError):
    """Raised when an upstream LLM HTTP request fails."""

    def __init__(self, message: str, *, upstream_status: int | None = None) -> None:
        super().__init__(message, status_code=502, code="llm_upstream_error")
        self.upstream_status = upstream_status


class LLMSchemaError(LLMError):
    """Raised when the LLM output is not valid JSON matching the required schema."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=502, code="llm_schema_error")


class LLMStreamCancelled(LLMError):
    """Raised internally when a streaming LLM request is cancelled mid-flight."""

    def __init__(self, message: str = "Streaming request cancelled.") -> None:
        super().__init__(message, status_code=499, code="stream_cancelled")


def redact_secret(text: str, secret: str) -> str:
    if not text:
        return ""
    if secret and len(secret) >= 3:
        return text.replace(secret, "[REDACTED]")
    return text


_GLOSS_SCHEMA_HINT_KEYS: frozenset[str] = frozenset(
    {
        "job_state",
        "complete_for_job",
        "what_else_to_write",
        "missing_next",
        "status",
        "rollup_state",
        "example_text",
        "example",
        "sections",
        "job",
    }
)


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse a JSON object from LLM text, stripping markdown code fences if present."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise LLMSchemaError("Model returned empty text instead of a JSON object.")

    cleaned = raw_text.strip()
    try:
        direct = json.loads(cleaned)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass

    candidates: list[str] = []
    for m in _CODE_FENCE_RE.finditer(cleaned):
        fenced = m.group(1).strip()
        if fenced:
            candidates.append(fenced)
    candidates.append(cleaned)

    decoder = json.JSONDecoder()
    first_dict: dict[str, Any] | None = None
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                if _GLOSS_SCHEMA_HINT_KEYS.intersection(parsed.keys()):
                    return parsed
                if first_dict is None:
                    first_dict = parsed
        except json.JSONDecodeError:
            pass

        brace_idx = candidate.find("{")
        while brace_idx != -1:
            try:
                parsed, _ = decoder.raw_decode(candidate[brace_idx:])
                if isinstance(parsed, dict):
                    if _GLOSS_SCHEMA_HINT_KEYS.intersection(parsed.keys()):
                        return parsed
                    if first_dict is None:
                        first_dict = parsed
            except json.JSONDecodeError:
                pass
            brace_idx = candidate.find("{", brace_idx + 1)

    if first_dict is not None:
        return first_dict

    raise LLMSchemaError("Failed to parse a valid JSON object from model response.")


def validate_accuracy_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize frontier Red/Yellow/Green grading output."""
    if not isinstance(payload, dict):
        raise LLMSchemaError("Accuracy payload must be a JSON object.")

    raw_status = payload.get("status")
    if not isinstance(raw_status, str):
        raise LLMSchemaError("Accuracy response is missing string field 'status'.")
    status = raw_status.strip().lower()
    if status not in ("green", "yellow", "red"):
        raise LLMSchemaError(
            f"Invalid accuracy status '{raw_status}'. Expected 'red', 'yellow', or 'green'."
        )

    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise LLMSchemaError("Accuracy response is missing non-empty string field 'summary'.")

    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise LLMSchemaError("Accuracy response is missing non-empty string field 'rationale'.")

    raw_citations = payload.get("citations", [])
    if raw_citations is None:
        raw_citations = []
    if not isinstance(raw_citations, list):
        raise LLMSchemaError("Accuracy field 'citations' must be a JSON array.")

    citations: list[dict[str, str]] = []
    for item in raw_citations:
        if isinstance(item, str) and item.strip():
            citations.append(
                {
                    "source": "",
                    "locator": item.strip(),
                    "excerpt": "",
                    "note": "",
                }
            )
        elif isinstance(item, dict):
            source = str(
                item.get("source") or item.get("doc_title") or item.get("doc_id") or item.get("work") or ""
            ).strip()
            locator = str(
                item.get("locator") or item.get("page") or item.get("pages") or item.get("citation") or ""
            ).strip()
            excerpt = str(item.get("excerpt") or item.get("quote") or item.get("passage") or "").strip()
            note = str(item.get("note") or item.get("claim") or "").strip()
            if source or locator or excerpt or note:
                citations.append(
                    {
                        "source": source,
                        "locator": locator,
                        "excerpt": excerpt,
                        "note": note,
                    }
                )
        else:
            raise LLMSchemaError("Each item in 'citations' must be an object or non-empty string.")

    return {
        "status": status,
        "summary": summary.strip(),
        "rationale": rationale.strip(),
        "citations": citations,
    }


def _normalize_string_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise LLMSchemaError(f"Coaching field '{field_name}' must be an array of strings.")
    items: list[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise LLMSchemaError(f"Coaching field '{field_name}' must contain only strings.")
        cleaned = entry.strip()
        if cleaned:
            items.append(cleaned)
    return items


def validate_coach_payload(
    payload: dict[str, Any],
    *,
    draft_text: str = "",
    sentence_count: int = 0,
) -> dict[str, Any]:
    """Validate and synchronize real-time coach output across both key conventions."""
    if not isinstance(payload, dict):
        raise LLMSchemaError("Coaching payload must be a JSON object.")

    has_job_state = "job_state" in payload or "complete_for_job" in payload
    has_missing = "what_else_to_write" in payload or "missing_next" in payload
    if not (has_job_state and has_missing):
        raise LLMSchemaError(
            "Coaching response must include 'job_state' (or 'complete_for_job') and "
            "'what_else_to_write' (or 'missing_next')."
        )

    raw_state = payload.get("job_state")
    raw_complete = payload.get("complete_for_job")

    if raw_state is not None:
        if not isinstance(raw_state, str):
            raise LLMSchemaError("Coaching field 'job_state' must be a string.")
        norm_state = raw_state.strip().lower().replace(" ", "_").replace("-", "_")
        state_aliases = {
            "not_started": "not_started",
            "unstarted": "not_started",
            "empty": "not_started",
            "partial": "partial",
            "partially_met": "partial",
            "in_progress": "partial",
            "incomplete": "partial",
            "satisfied": "satisfied",
            "complete": "satisfied",
            "completed": "satisfied",
            "met": "satisfied",
        }
        if norm_state not in state_aliases:
            raise LLMSchemaError(
                f"Invalid coaching job_state '{raw_state}'. Expected not_started, partial, or satisfied."
            )
        job_state = state_aliases[norm_state]
    else:
        if not isinstance(raw_complete, bool):
            raise LLMSchemaError("Coaching field 'complete_for_job' must be a boolean.")
        if raw_complete:
            job_state = "satisfied"
        elif not (draft_text or "").strip():
            job_state = "not_started"
        else:
            job_state = "partial"

    complete_for_job = job_state == "satisfied"

    raw_what_else = (
        payload["what_else_to_write"]
        if "what_else_to_write" in payload
        else payload.get("missing_next")
    )
    what_else = _normalize_string_list(raw_what_else, "what_else_to_write")[:3]

    raw_fulfilled = (
        payload["fulfilled"] if "fulfilled" in payload else payload.get("fulfilled_points")
    )
    fulfilled = _normalize_string_list(raw_fulfilled, "fulfilled")

    raw_note = (
        payload["sentence_note"] if "sentence_note" in payload else payload.get("scope_note", "")
    )
    if raw_note is None:
        raw_note = ""
    if not isinstance(raw_note, str):
        raise LLMSchemaError("Coaching field 'sentence_note'/'scope_note' must be a string.")
    sentence_note = raw_note.strip()

    if sentence_count > 3 and "sentence" not in sentence_note.lower():
        budget_msg = (
            f"Currently {sentence_count} sentences (target budget is 1-3 sentences); "
            "tighten clauses or leave downstream moves to sibling parts."
        )
        sentence_note = f"{sentence_note} {budget_msg}".strip()

    return {
        "job_state": job_state,
        "complete_for_job": complete_for_job,
        "what_else_to_write": what_else,
        "missing_next": list(what_else),
        "fulfilled": fulfilled,
        "fulfilled_points": list(fulfilled),
        "sentence_note": sentence_note,
        "scope_note": sentence_note,
    }


def validate_example_payload(payload: dict[str, Any]) -> str:
    if not isinstance(payload, dict):
        raise LLMSchemaError("Example payload must be a JSON object.")
    example = payload.get("example_text") or payload.get("example")
    if not isinstance(example, str) or not example.strip():
        raise LLMSchemaError("Example generation response is missing non-empty 'example_text'.")
    return " ".join(example.split()).strip()


def validate_paragraph_rollup_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize Paragraph-level job-fulfillment rollup LLM JSON output."""
    if not isinstance(payload, dict):
        raise LLMSchemaError("Paragraph rollup payload must be a JSON object.")

    raw_state = (
        payload.get("rollup_state")
        if "rollup_state" in payload
        else (
            payload.get("status")
            if "status" in payload
            else payload.get("job_state")
        )
    )
    if raw_state is not None:
        if not isinstance(raw_state, str):
            raise LLMSchemaError("Paragraph rollup field 'rollup_state' must be a string.")
        norm_state = raw_state.strip().lower().replace(" ", "_").replace("-", "_")
        aliases = {
            "not_started": "not_started",
            "unstarted": "not_started",
            "empty": "not_started",
            "partial": "partial",
            "partially_met": "partial",
            "in_progress": "partial",
            "incomplete": "partial",
            "satisfied": "satisfied",
            "complete": "satisfied",
            "completed": "satisfied",
            "met": "satisfied",
        }
        if norm_state not in aliases:
            raise LLMSchemaError(
                f"Invalid paragraph rollup_state '{raw_state}'. Expected not_started, partial, or satisfied."
            )
        rollup_state = aliases[norm_state]
    elif isinstance(payload.get("complete_for_job"), bool):
        rollup_state = "satisfied" if payload["complete_for_job"] else "partial"
    else:
        raise LLMSchemaError("Paragraph rollup response is missing 'rollup_state' (or 'status').")

    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise LLMSchemaError("Paragraph rollup response is missing non-empty string field 'summary'.")

    raw_fulfilled = (
        payload["fulfilled_aspects"]
        if "fulfilled_aspects" in payload
        else payload.get("fulfilled", [])
    )
    fulfilled_aspects = _normalize_string_list(raw_fulfilled, "fulfilled_aspects")

    raw_gaps = (
        payload["remaining_gaps"]
        if "remaining_gaps" in payload
        else (
            payload["remaining_items"]
            if "remaining_items" in payload
            else (
                payload["what_else_to_write"]
                if "what_else_to_write" in payload
                else payload.get("missing_next", [])
            )
        )
    )
    remaining_gaps = _normalize_string_list(raw_gaps, "remaining_gaps")

    raw_note = (
        payload["coherence_note"]
        if "coherence_note" in payload
        else payload.get("scope_note", payload.get("note", ""))
    )
    if raw_note is None:
        raw_note = ""
    if not isinstance(raw_note, str):
        raise LLMSchemaError("Paragraph rollup field 'coherence_note' must be a string.")

    return {
        "rollup_state": rollup_state,
        "status": rollup_state,
        "summary": summary.strip(),
        "fulfilled_aspects": fulfilled_aspects,
        "remaining_gaps": remaining_gaps,
        "coherence_note": raw_note.strip(),
    }


def _extract_coach_fields_from_brace(text: str) -> dict[str, Any]:
    """Attempt full or progressive top-level coach JSON field extraction starting at a `{`."""
    if not text or not text.startswith("{"):
        return {}

    decoder = json.JSONDecoder()
    raw_fields: dict[str, Any] = {}

    try:
        full_obj, _ = decoder.raw_decode(text)
        if isinstance(full_obj, dict):
            raw_fields = full_obj
    except json.JSONDecodeError:
        i = 1
        n = len(text)
        while i < n:
            while i < n and text[i] in " \t\r\n,":
                i += 1
            if i >= n or text[i] == "}":
                break
            if text[i] != '"':
                break
            try:
                key, next_i = decoder.raw_decode(text, i)
            except json.JSONDecodeError:
                break
            if not isinstance(key, str):
                break
            i = next_i
            while i < n and text[i] in " \t\r\n":
                i += 1
            if i >= n or text[i] != ":":
                break
            i += 1
            while i < n and text[i] in " \t\r\n":
                i += 1
            if i >= n:
                break
            try:
                val, next_i = decoder.raw_decode(text, i)
                raw_fields[key] = val
                i = next_i
            except json.JSONDecodeError:
                if text[i] == "[":
                    items: list[str] = []
                    j = i + 1
                    while j < n:
                        while j < n and text[j] in " \t\r\n,":
                            j += 1
                        if j >= n or text[j] == "]":
                            break
                        try:
                            elem, next_j = decoder.raw_decode(text, j)
                        except json.JSONDecodeError:
                            break
                        if isinstance(elem, str) and elem.strip():
                            items.append(elem.strip())
                        j = next_j
                    if items:
                        raw_fields[key] = items
                break

    partial: dict[str, Any] = {}
    if isinstance(raw_fields.get("job_state"), str):
        norm = raw_fields["job_state"].strip().lower().replace(" ", "_").replace("-", "_")
        if norm in ("not_started", "partial", "satisfied"):
            partial["job_state"] = norm
        elif norm in ("complete", "completed", "met"):
            partial["job_state"] = "satisfied"
        elif norm in ("in_progress", "incomplete", "partially_met"):
            partial["job_state"] = "partial"
        elif norm in ("unstarted", "empty"):
            partial["job_state"] = "not_started"
    elif isinstance(raw_fields.get("complete_for_job"), bool):
        partial["job_state"] = "satisfied" if raw_fields["complete_for_job"] else "partial"

    raw_what = (
        raw_fields.get("what_else_to_write")
        if "what_else_to_write" in raw_fields
        else raw_fields.get("missing_next")
    )
    if isinstance(raw_what, list):
        bullets = [x.strip() for x in raw_what if isinstance(x, str) and x.strip()][:3]
        if bullets:
            partial["what_else_to_write"] = bullets

    raw_fulfilled = (
        raw_fields.get("fulfilled")
        if "fulfilled" in raw_fields
        else raw_fields.get("fulfilled_points")
    )
    if isinstance(raw_fulfilled, list):
        fulfilled = [x.strip() for x in raw_fulfilled if isinstance(x, str) and x.strip()]
        if fulfilled:
            partial["fulfilled"] = fulfilled

    raw_note = (
        raw_fields.get("sentence_note")
        if "sentence_note" in raw_fields
        else raw_fields.get("scope_note")
    )
    if isinstance(raw_note, str) and raw_note.strip():
        partial["sentence_note"] = raw_note.strip()

    return partial


def extract_partial_coach_fields(raw_buffer: str) -> dict[str, Any]:
    """Best-effort progressive extraction of completed top-level coach JSON fields while streaming.

    Checks direct leading JSON, closed or in-flight markdown code fences, and every subsequent
    `{` offset so mathematical/philosophical preamble like `{M, g}` never breaks streaming deltas.
    """
    if not isinstance(raw_buffer, str) or not raw_buffer.strip():
        return {}

    leading = raw_buffer.lstrip()
    if leading.startswith("{"):
        direct = _extract_coach_fields_from_brace(leading)
        if direct:
            return direct

    candidates: list[str] = []

    # 1. Closed code fences (` ```json ... ``` `)
    for m in _CODE_FENCE_RE.finditer(raw_buffer):
        fenced = m.group(1).strip()
        if fenced:
            candidates.append(fenced)

    # 2. Paired and unclosed (mid-stream) code fences
    fence_matches = list(_FENCE_MARKER_RE.finditer(raw_buffer))
    idx_f = 0
    while idx_f < len(fence_matches):
        open_m = fence_matches[idx_f]
        if idx_f + 1 < len(fence_matches):
            close_m = fence_matches[idx_f + 1]
            body = raw_buffer[open_m.end() : close_m.start()].strip()
            idx_f += 2
        else:
            body = raw_buffer[open_m.end() :].strip()
            idx_f += 1
        if body and body not in candidates:
            candidates.append(body)

    # 3. Full raw buffer fallback (scanning all `{` offsets)
    candidates.append(raw_buffer)

    for candidate in candidates:
        brace_idx = candidate.find("{")
        while brace_idx != -1:
            partial = _extract_coach_fields_from_brace(candidate[brace_idx:])
            if partial:
                return partial
            brace_idx = candidate.find("{", brace_idx + 1)

    return {}


class LLMClient:
    """Stateless stdlib HTTP client for Gemini, Anthropic, and OpenAI-compatible JSON & SSE endpoints."""

    def __init__(self, timeout_seconds: float = 45.0) -> None:
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def validate_config(
        *,
        provider: str,
        model: str,
        api_key: str,
        base_url: str = "",
    ) -> tuple[str, str, str, str]:
        prov = (provider or "").strip().lower()
        if prov not in VALID_PROVIDERS:
            raise LLMConfigError(
                f"Unsupported LLM provider '{provider}'. Choose gemini, anthropic, or openai.",
                code="invalid_provider",
            )
        clean_model = (model or "").strip()
        if not clean_model:
            raise LLMConfigError(f"Model name is empty for provider '{prov}'.", code="missing_model")
        if not isinstance(api_key, str):
            raise LLMConfigError(
                f"API key for provider '{prov}' must be a string.",
                code="invalid_api_key",
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in api_key):
            raise LLMConfigError(
                f"API key for provider '{prov}' contains invalid control characters.",
                code="invalid_api_key",
            )
        clean_key = api_key.strip()
        if not clean_key:
            raise LLMConfigError(
                f"No API key configured for provider '{prov}'. Add your API key in Settings.",
                code="missing_api_key",
            )
        raw_base = (base_url or "").strip().rstrip("/") or PROVIDER_PRESETS[prov]["default_base_url"]
        try:
            effective_base = validate_http_url(raw_base, field_name="base_url", allow_empty=False).rstrip("/")
        except ValueError as exc:
            raise LLMConfigError(str(exc), code="invalid_base_url") from exc
        return prov, clean_model, clean_key, effective_base

    @staticmethod
    def _read_bounded_bytes(resp: Any, max_bytes: int, provider: str) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(min(65536, max_bytes - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise LLMUpstreamError(f"Upstream {provider} response exceeded maximum permitted size.")
            chunks.append(chunk)
        return b"".join(chunks)

    def _generate_raw_text(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        base_url: str = "",
        timeout_seconds: float | None = None,
    ) -> str:
        prov, clean_model, clean_key, effective_base = self.validate_config(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds

        url, headers, body = self._build_wire_request(
            provider=prov,
            base_url=effective_base,
            model=clean_model,
            api_key=clean_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            stream=False,
        )

        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = self._read_bounded_bytes(resp, MAX_LLM_RESPONSE_BYTES, prov)
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(MAX_LLM_ERROR_BYTES).decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            finally:
                exc.close()
            safe_detail = redact_secret(err_body, clean_key).strip()[:500]
            msg = f"Upstream {prov} API returned HTTP {exc.code}"
            if safe_detail:
                msg = f"{msg}: {safe_detail}"
            raise LLMUpstreamError(msg, upstream_status=exc.code) from exc
        except urllib.error.URLError as exc:
            safe_reason = redact_secret(str(exc.reason), clean_key)
            raise LLMUpstreamError(
                f"Could not reach {prov} API endpoint ({safe_reason})."
            ) from exc
        except TimeoutError as exc:
            raise LLMUpstreamError(f"Timed out waiting for {prov} API response.") from exc
        except (http.client.HTTPException, OSError) as exc:
            safe_err = redact_secret(str(exc), clean_key)
            raise LLMUpstreamError(
                f"Connection error communicating with {prov} API ({safe_err})."
            ) from exc

        try:
            wire_json = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LLMUpstreamError(f"Upstream {prov} API did not return valid JSON.") from exc

        return self._extract_wire_text(prov, wire_json)

    def generate_json(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        base_url: str = "",
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        raw_text = self._generate_raw_text(
            provider=provider,
            model=model,
            api_key=api_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
        )
        return extract_json_object(raw_text)

    def stream_text(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        base_url: str = "",
        timeout_seconds: float | None = None,
        on_fallback: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Iterator[str]:
        """Yield incremental text deltas via true incremental SSE across Gemini, Anthropic, and OpenAI.

        Handles UTF-8 multi-byte chunk splits, leading BOM, LF/CRLF/bare-CR line endings, bounded
        line/error reads, secret redaction before truncation, early cancellation checks, and JSON fallback.
        """
        prov, clean_model, clean_key, effective_base = self.validate_config(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        if should_cancel is not None and should_cancel():
            raise LLMStreamCancelled("Streaming request cancelled.")

        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds

        url, headers, body = self._build_wire_request(
            provider=prov,
            base_url=effective_base,
            model=clean_model,
            api_key=clean_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            stream=True,
        )

        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            code = exc.code
            err_body = ""
            try:
                err_body = exc.read(MAX_LLM_ERROR_BYTES).decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            finally:
                exc.close()
            if code in STREAM_FALLBACK_STATUSES:
                if on_fallback is not None:
                    on_fallback(f"http_{code}")
                if should_cancel is not None and should_cancel():
                    raise LLMStreamCancelled("Streaming request cancelled.")
                fallback_text = self._generate_raw_text(
                    provider=prov,
                    model=clean_model,
                    api_key=clean_key,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    base_url=effective_base,
                    timeout_seconds=timeout,
                )
                if should_cancel is not None and should_cancel():
                    raise LLMStreamCancelled("Streaming request cancelled.")
                if fallback_text:
                    yield fallback_text
                return
            safe_detail = redact_secret(err_body, clean_key).strip()[:500]
            msg = f"Upstream {prov} API returned HTTP {code}"
            if safe_detail:
                msg = f"{msg}: {safe_detail}"
            raise LLMUpstreamError(redact_secret(msg, clean_key), upstream_status=code) from exc
        except urllib.error.URLError as exc:
            safe_reason = redact_secret(str(exc.reason), clean_key)
            raise LLMUpstreamError(
                redact_secret(f"Could not reach {prov} API endpoint ({safe_reason}).", clean_key)
            ) from exc
        except TimeoutError as exc:
            raise LLMUpstreamError(f"Timed out waiting for {prov} API response.") from exc
        except (http.client.HTTPException, OSError) as exc:
            safe_err = redact_secret(str(exc), clean_key)
            raise LLMUpstreamError(
                redact_secret(f"Connection error communicating with {prov} API ({safe_err}).", clean_key)
            ) from exc

        try:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                if on_fallback is not None:
                    on_fallback("json_content_type")
                raw_bytes = self._read_bounded_bytes(resp, MAX_LLM_RESPONSE_BYTES, prov)
                if should_cancel is not None and should_cancel():
                    raise LLMStreamCancelled("Streaming request cancelled.")
                try:
                    wire_json = json.loads(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise LLMUpstreamError(
                        f"Upstream {prov} API did not return valid JSON."
                    ) from exc
                fallback_text = self._extract_wire_text(prov, wire_json)
                if fallback_text:
                    yield fallback_text
                return

            event_name = ""
            data_lines: list[str] = []

            def dispatch_frame(ev: str, lines: list[str]) -> tuple[str, bool]:
                if not lines:
                    return "", False
                payload_str = "\n".join(lines).strip()
                if not payload_str:
                    return "", False
                if payload_str == "[DONE]":
                    return "", True
                try:
                    frame_json = json.loads(payload_str)
                except json.JSONDecodeError as exc:
                    safe_snippet = redact_secret(payload_str, clean_key)[:200]
                    raise LLMUpstreamError(
                        f"Upstream {prov} SSE frame contained invalid JSON ({safe_snippet})."
                    ) from exc
                return self._extract_stream_delta(
                    prov,
                    ev,
                    frame_json,
                    api_key=clean_key,
                )

            def process_line(line: str) -> tuple[str, bool, bool]:
                """Process one SSE line; returns `(delta, is_done, dispatched)`."""
                nonlocal event_name, data_lines
                if line == "":
                    if should_cancel is not None and should_cancel():
                        raise LLMStreamCancelled("Streaming request cancelled.")
                    ev_cur, lines_cur = event_name, data_lines
                    event_name = ""
                    data_lines = []
                    delta, is_done = dispatch_frame(ev_cur, lines_cur)
                    return delta, is_done, True

                if line.startswith(":"):
                    if should_cancel is not None and should_cancel():
                        raise LLMStreamCancelled("Streaming request cancelled.")
                    return "", False, False

                field, sep, value = line.partition(":")
                if not sep:
                    field = line
                    value = ""
                elif value.startswith(" "):
                    value = value[1:]

                if field == "event":
                    event_name = value.strip()
                elif field == "data":
                    data_lines.append(value)
                return "", False, False

            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            buf = ""
            first_text_seen = False
            pending_cr = False
            read_fn = getattr(resp, "read1", resp.read)

            while True:
                if should_cancel is not None and should_cancel():
                    raise LLMStreamCancelled("Streaming request cancelled.")
                raw_chunk = read_fn(4096)
                eof = not raw_chunk
                text_chunk = decoder.decode(raw_chunk, final=eof)
                if not first_text_seen and text_chunk:
                    first_text_seen = True
                    if text_chunk.startswith("\ufeff"):
                        text_chunk = text_chunk[1:]

                if pending_cr:
                    if text_chunk.startswith("\n"):
                        text_chunk = text_chunk[1:]
                    pending_cr = False

                if text_chunk:
                    buf += text_chunk
                    if len(buf) > MAX_SSE_LINE_CHARS:
                        raise LLMUpstreamError(f"Upstream {prov} SSE line exceeded maximum size.")

                # Extract complete lines terminated by \r\n, \n, or bare \r (WHATWG SSE spec).
                stop_stream = False
                while buf:
                    idx_n = buf.find("\n")
                    idx_r = buf.find("\r")
                    if idx_n == -1 and idx_r == -1:
                        break
                    if idx_r != -1 and (idx_n == -1 or idx_r < idx_n):
                        if idx_r == len(buf) - 1 and not eof:
                            # Hold trailing \r to check if next chunk starts with \n.
                            line = buf[:idx_r]
                            buf = ""
                            pending_cr = True
                        else:
                            line = buf[:idx_r]
                            if idx_r + 1 < len(buf) and buf[idx_r + 1] == "\n":
                                buf = buf[idx_r + 2 :]
                            else:
                                buf = buf[idx_r + 1 :]
                    else:
                        line = buf[:idx_n]
                        buf = buf[idx_n + 1 :]

                    delta, is_done, _ = process_line(line)
                    if delta:
                        yield delta
                    if is_done:
                        stop_stream = True
                        break

                if stop_stream:
                    break

                if eof:
                    if buf:
                        delta, is_done, _ = process_line(buf)
                        buf = ""
                        if delta:
                            yield delta
                        if is_done:
                            break
                    if data_lines:
                        if should_cancel is not None and should_cancel():
                            raise LLMStreamCancelled("Streaming request cancelled.")
                        delta, _ = dispatch_frame(event_name, data_lines)
                        event_name = ""
                        data_lines = []
                        if delta:
                            yield delta
                    break
        except LLMError:
            raise
        except TimeoutError as exc:
            raise LLMUpstreamError(f"Timed out streaming from {prov} API.") from exc
        except (http.client.HTTPException, OSError) as exc:
            safe_err = redact_secret(str(exc), clean_key)
            raise LLMUpstreamError(
                redact_secret(f"Connection error streaming from {prov} API ({safe_err}).", clean_key)
            ) from exc
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def iter_stream_text(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        base_url: str = "",
        timeout_seconds: float | None = None,
        on_fallback: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> Iterator[str]:
        """Backward-compatible alias for `stream_text()`."""
        return self.stream_text(
            provider=provider,
            model=model,
            api_key=api_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            on_fallback=on_fallback,
            should_cancel=should_cancel,
        )

    def stream_generate_json(
        self,
        *,
        provider: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        base_url: str = "",
        timeout_seconds: float | None = None,
        on_delta: Callable[[str], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        on_fallback: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Stream JSON generation over SSE (with automatic JSON fallback) and parse the resulting JSON object."""
        chunks: list[str] = []
        stream_iter = self.stream_text(
            provider=provider,
            model=model,
            api_key=api_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            on_fallback=on_fallback,
            should_cancel=should_cancel,
        )
        try:
            for chunk in stream_iter:
                if should_cancel is not None and should_cancel():
                    raise LLMStreamCancelled("Streaming request cancelled.")
                if chunk:
                    chunks.append(chunk)
                    if on_delta is not None:
                        on_delta(chunk)
        finally:
            stream_iter.close()
        return extract_json_object("".join(chunks))

    @staticmethod
    def _build_wire_request(
        *,
        provider: str,
        base_url: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        stream: bool = False,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        clean_base = base_url.rstrip("/")
        if provider == "gemini":
            if clean_base.lower().endswith("/v1beta"):
                clean_base = clean_base[: -len("/v1beta")]
            model_id = model[len("models/") :] if model.startswith("models/") else model
            encoded_model = urllib.parse.quote(model_id, safe="-_.")
            if stream:
                url = f"{clean_base}/v1beta/models/{encoded_model}:streamGenerateContent?alt=sse"
            else:
                url = f"{clean_base}/v1beta/models/{encoded_model}:generateContent"
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
            if stream:
                headers["Accept"] = "text/event-stream, application/json"
            body = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "responseMimeType": "application/json",
                },
            }
            return url, headers, body

        if provider == "anthropic":
            if clean_base.lower().endswith("/v1"):
                clean_base = clean_base[: -len("/v1")]
            url = f"{clean_base}/v1/messages"
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
            if stream:
                headers["Accept"] = "text/event-stream, application/json"
            body: dict[str, Any] = {
                "model": model,
                "max_tokens": 4096,
                "temperature": 0.2,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
            if stream:
                body["stream"] = True
            return url, headers, body

        # OpenAI-compatible
        if clean_base.lower().endswith("/v1"):
            clean_base = clean_base[: -len("/v1")]
        url = f"{clean_base}/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if stream:
            headers["Accept"] = "text/event-stream, application/json"
        body = {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if not _OPENAI_NO_TEMP_MODEL_RE.match(model.strip()):
            body["temperature"] = 0.2
        if stream:
            body["stream"] = True
        return url, headers, body

    @staticmethod
    def _extract_stream_delta(
        provider: str,
        event_name: str,
        frame_json: Any,
        *,
        api_key: str = "",
    ) -> tuple[str, bool]:
        """Extract `(text_delta, is_done)` from one parsed upstream SSE JSON frame."""
        if provider == "gemini" and isinstance(frame_json, list):
            all_chunks: list[str] = []
            done_any = False
            for item in frame_json:
                ch, dn = LLMClient._extract_stream_delta(provider, event_name, item, api_key=api_key)
                if ch:
                    all_chunks.append(ch)
                if dn:
                    done_any = True
            return "".join(all_chunks), done_any

        if not isinstance(frame_json, dict):
            return "", False

        # Upstream error payload delivered inside an SSE event (ignore empty error '' or {})
        raw_err = frame_json.get("error")
        has_err_obj = (isinstance(raw_err, dict) and bool(raw_err)) or (
            isinstance(raw_err, str) and bool(raw_err.strip())
        )
        if event_name == "error" or frame_json.get("type") == "error" or has_err_obj:
            if isinstance(raw_err, dict) and raw_err:
                detail = str(raw_err.get("message") or json.dumps(raw_err))
            else:
                detail = str(raw_err or json.dumps(frame_json))
            safe_detail = redact_secret(detail, api_key)[:500]
            raise LLMUpstreamError(f"Upstream {provider} stream error: {safe_detail}")

        if provider == "gemini":
            prompt_fb = frame_json.get("promptFeedback")
            if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                raise LLMUpstreamError(
                    f"Gemini blocked prompt: {prompt_fb['blockReason']}."
                )
            candidates = frame_json.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                return "", False
            first = candidates[0]
            if not isinstance(first, dict):
                return "", False
            finish_reason = str(first.get("finishReason") or "").upper()
            content = first.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            chunks = (
                [
                    p["text"]
                    for p in parts
                    if isinstance(p, dict)
                    and not p.get("thought")
                    and isinstance(p.get("text"), str)
                ]
                if isinstance(parts, list)
                else []
            )
            if finish_reason in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "MAX_TOKENS"):
                if not chunks:
                    raise LLMUpstreamError(f"Gemini stream terminated early ({finish_reason}).")
            return "".join(chunks), False

        if provider == "anthropic":
            ev_type = str(frame_json.get("type") or event_name or "").strip()
            if ev_type == "message_stop":
                return "", True
            if ev_type == "message_delta":
                delta_obj = frame_json.get("delta")
                if isinstance(delta_obj, dict) and delta_obj.get("stop_reason") == "max_tokens":
                    raise LLMUpstreamError("Anthropic response truncated at max_tokens.")
                return "", False
            if ev_type == "content_block_delta":
                delta = frame_json.get("delta")
                if (
                    isinstance(delta, dict)
                    and delta.get("type") == "text_delta"
                    and isinstance(delta.get("text"), str)
                ):
                    return delta["text"], False
                return "", False
            if ev_type == "content_block_start":
                blk = frame_json.get("content_block")
                if (
                    isinstance(blk, dict)
                    and blk.get("type") == "text"
                    and isinstance(blk.get("text"), str)
                    and blk["text"]
                ):
                    return blk["text"], False
            return "", False

        # OpenAI-compatible
        choices = frame_json.get("choices")
        if not isinstance(choices, list) or not choices:
            return "", False
        first = choices[0]
        if not isinstance(first, dict):
            return "", False
        if first.get("finish_reason") == "length":
            raise LLMUpstreamError("OpenAI response truncated at token length limit.")
        delta = first.get("delta")
        if isinstance(delta, dict):
            refusal = delta.get("refusal")
            if isinstance(refusal, str) and refusal.strip():
                raise LLMUpstreamError(f"OpenAI model refused request: {refusal.strip()[:300]}")
            content = delta.get("content")
            if isinstance(content, str):
                return content, False
            return "", False
        msg = first.get("message")
        if isinstance(msg, dict):
            refusal = msg.get("refusal")
            if isinstance(refusal, str) and refusal.strip():
                raise LLMUpstreamError(f"OpenAI model refused request: {refusal.strip()[:300]}")
            if isinstance(msg.get("content"), str):
                return msg["content"], False
        return "", False

    @staticmethod
    def _extract_wire_text(provider: str, wire_json: Any) -> str:
        if provider == "gemini" and isinstance(wire_json, list):
            chunks: list[str] = []
            for item in wire_json:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("error"), dict) and item["error"]:
                    detail = str(item["error"].get("message") or json.dumps(item["error"]))
                    raise LLMUpstreamError(f"Gemini error: {detail[:500]}")
                prompt_fb = item.get("promptFeedback")
                if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                    raise LLMUpstreamError(f"Gemini blocked prompt: {prompt_fb['blockReason']}.")
                candidates = item.get("candidates")
                if not isinstance(candidates, list) or not candidates:
                    continue
                content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list):
                    for p in parts:
                        if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str):
                            chunks.append(p["text"])
            return "".join(chunks)

        if not isinstance(wire_json, dict):
            raise LLMSchemaError(f"Expected JSON object envelope from {provider}.")

        if provider == "gemini":
            prompt_fb = wire_json.get("promptFeedback")
            if isinstance(prompt_fb, dict) and prompt_fb.get("blockReason"):
                raise LLMUpstreamError(f"Gemini blocked prompt: {prompt_fb['blockReason']}.")
            candidates = wire_json.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                raise LLMSchemaError("Gemini response contained no candidates.")
            first = candidates[0] if isinstance(candidates[0], dict) else {}
            finish_reason = str(first.get("finishReason") or "").upper()
            content = first.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            if not isinstance(parts, list) or not parts:
                if finish_reason in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "MAX_TOKENS"):
                    raise LLMUpstreamError(f"Gemini response ended with {finish_reason}.")
                raise LLMSchemaError("Gemini candidate contained no text parts.")
            chunks = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
            ]
            return "".join(chunks)

        if provider == "anthropic":
            if wire_json.get("stop_reason") == "max_tokens":
                raise LLMUpstreamError("Anthropic response truncated at max_tokens.")
            content_blocks = wire_json.get("content")
            if not isinstance(content_blocks, list) or not content_blocks:
                raise LLMSchemaError("Anthropic response contained no content blocks.")
            chunks = [
                blk["text"]
                for blk in content_blocks
                if isinstance(blk, dict)
                and blk.get("type") == "text"
                and isinstance(blk.get("text"), str)
            ]
            return "".join(chunks)

        # OpenAI-compatible
        choices = wire_json.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMSchemaError("OpenAI response contained no choices.")
        first = choices[0] if isinstance(choices[0], dict) else {}
        if first.get("finish_reason") == "length":
            raise LLMUpstreamError("OpenAI response truncated at token length limit.")
        msg = first.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("refusal"), str) and msg["refusal"].strip():
            raise LLMUpstreamError(f"OpenAI model refused request: {msg['refusal'].strip()[:300]}")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, str):
            raise LLMSchemaError("OpenAI choice message contained no string content.")
        return content
