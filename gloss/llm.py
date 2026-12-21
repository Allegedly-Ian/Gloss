"""Multi-provider BYOK LLM client (`gemini`, `anthropic`, `openai`) using Python stdlib only."""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import PROVIDER_PRESETS, VALID_PROVIDERS

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)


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


def redact_secret(text: str, secret: str) -> str:
    if not text:
        return ""
    if secret and len(secret) >= 3:
        return text.replace(secret, "[REDACTED]")
    return text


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
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

        brace_idx = candidate.find("{")
        while brace_idx != -1:
            try:
                parsed, _ = decoder.raw_decode(candidate[brace_idx:])
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
            brace_idx = candidate.find("{", brace_idx + 1)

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


class LLMClient:
    """Stateless stdlib HTTP client for Gemini, Anthropic, and OpenAI-compatible JSON endpoints."""

    def __init__(self, timeout_seconds: float = 45.0) -> None:
        self.timeout_seconds = timeout_seconds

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
        prov = (provider or "").strip().lower()
        if prov not in VALID_PROVIDERS:
            raise LLMConfigError(
                f"Unsupported LLM provider '{provider}'. Choose gemini, anthropic, or openai.",
                code="invalid_provider",
            )
        clean_model = (model or "").strip()
        if not clean_model:
            raise LLMConfigError(f"Model name is empty for provider '{prov}'.", code="missing_model")
        clean_key = (api_key or "").strip()
        if not clean_key:
            raise LLMConfigError(
                f"No API key configured for provider '{prov}'. Add your API key in Settings.",
                code="missing_api_key",
            )

        effective_base = (base_url or "").strip().rstrip("/") or PROVIDER_PRESETS[prov]["default_base_url"]
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds

        url, headers, body = self._build_wire_request(
            provider=prov,
            base_url=effective_base,
            model=clean_model,
            api_key=clean_key,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
        )

        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
            except Exception:
                err_body = ""
            finally:
                exc.close()
            safe_detail = redact_secret(err_body, clean_key).strip()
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

        raw_text = self._extract_wire_text(prov, wire_json)
        return extract_json_object(raw_text)

    @staticmethod
    def _build_wire_request(
        *,
        provider: str,
        base_url: str,
        model: str,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        if provider == "gemini":
            model_id = model[len("models/") :] if model.startswith("models/") else model
            encoded_model = urllib.parse.quote(model_id, safe="-_.")
            url = f"{base_url}/v1beta/models/{encoded_model}:generateContent"
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }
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
            url = f"{base_url}/v1/messages"
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
            body = {
                "model": model,
                "max_tokens": 2048,
                "temperature": 0.2,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
            }
            return url, headers, body

        # OpenAI-compatible
        url = f"{base_url}/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        return url, headers, body

    @staticmethod
    def _extract_wire_text(provider: str, wire_json: Any) -> str:
        if not isinstance(wire_json, dict):
            raise LLMSchemaError(f"Expected JSON object envelope from {provider}.")

        if provider == "gemini":
            candidates = wire_json.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                raise LLMSchemaError("Gemini response contained no candidates.")
            content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
            parts = content.get("parts") if isinstance(content, dict) else None
            if not isinstance(parts, list) or not parts:
                raise LLMSchemaError("Gemini candidate contained no text parts.")
            chunks = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ]
            return "".join(chunks)

        if provider == "anthropic":
            content_blocks = wire_json.get("content")
            if not isinstance(content_blocks, list) or not content_blocks:
                raise LLMSchemaError("Anthropic response contained no content blocks.")
            chunks = [
                str(blk["text"])
                for blk in content_blocks
                if isinstance(blk, dict) and isinstance(blk.get("text"), str)
            ]
            return "".join(chunks)

        # OpenAI-compatible
        choices = wire_json.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMSchemaError("OpenAI response contained no choices.")
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, str):
            raise LLMSchemaError("OpenAI choice message contained no string content.")
        return content
