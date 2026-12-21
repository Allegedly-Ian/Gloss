"""Application domain services: real-time Part coaching, example generation, readings, and frontier accuracy grading."""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any, Callable, Iterator

from .config import VALID_PROVIDERS
from .db import Database, NotFoundError, ValidationError, utc_now_iso
from .library_mcp import (
    LibraryAuthError,
    LibraryConfigError,
    LibraryError,
    LibraryMCPClient,
    LibraryToolError,
    interpret_verify_quote_result,
)
from .llm import (
    LLMClient,
    LLMConfigError,
    LLMError,
    LLMSchemaError,
    LLMStreamCancelled,
    extract_json_object,
    extract_partial_coach_fields,
    validate_accuracy_payload,
    validate_coach_payload,
    validate_example_payload,
    validate_paragraph_rollup_payload,
)
from .outline_io import (
    parse_raw_outline_deterministic,
    summarize_outline_tree,
    validate_strict_outline_tree,
)
from .text_metrics import compute_part_grade_hash, extract_direct_quotes

if TYPE_CHECKING:
    from .config import ConfigStore


COACH_SYSTEM_PROMPT = """You are a crisp, rigorous academic philosophy writing coach inside Gloss.
Every paragraph in Gloss is divided into ordered Parts, and each Part is an atomic 1-to-3 sentence box with an explicit argumentative JOB.

CRITICAL SCOPE RULES:
1. Keep advice STRICTLY scoped to THIS Part's job. Review the sibling Parts' jobs in the enclosing paragraph and NEVER ask the author to write material assigned to an earlier or later sibling Part.
2. Target length for a Part is 1 to 3 academic sentences. Flag sentence-budget overrun if the draft exceeds 3 sentences.
3. Return ONLY a JSON object with these fields:
   - "job_state": one of "not_started", "partial", or "satisfied"
   - "fulfilled": array of brief strings naming aspects of THIS Part's job already accomplished
   - "what_else_to_write": array of 1 to 3 crisp, concrete bullets stating what else needs to be written in the remaining sentence(s) for THIS Part to accomplish its job (empty array [] if "job_state" is "satisfied")
   - "sentence_note": concise guidance on the 1-3 sentence budget and sibling-part scope boundary
"""

PARAGRAPH_ROLLUP_SYSTEM_PROMPT = """You are a rigorous academic philosophy structural coach inside Gloss evaluating whether an entire Paragraph—composed of ordered 1-to-3 sentence atomic Parts—collectively fulfills its stated Paragraph Job.

Review the Section context, the Paragraph's explicit JOB, and every constituent Part (its Part Job, current draft prose, sentence count against the 1-3 sentence budget, and Part-level coaching state).

Return ONLY a JSON object with these fields:
{
  "rollup_state": "not_started" | "partial" | "satisfied",
  "summary": "Crisp 1-2 sentence synthesis of how completely the paragraph fulfills its Paragraph Job",
  "fulfilled_aspects": ["Aspect of the Paragraph Job already accomplished across the Parts"],
  "remaining_gaps": ["Concrete inferential step, missing Part coverage, or budget/scope fix still needed (empty array [] if satisfied)"],
  "coherence_note": "Concise note on cross-Part transitions, redundancy, or scope drift"
}"""

EXAMPLE_SYSTEM_PROMPT = """You are an expert academic philosopher drafting an illustrative 1-to-3 sentence example ('what this Part might sound like') for a structured paper outline in Gloss.
RULES:
1. Stay strictly within THIS Part's assigned job—do not repeat material already covered by earlier sibling Parts or pre-empt later sibling Parts in the same paragraph.
2. Maintain seamless conceptual, terminological, and stylistic coherence with the enclosing Section, neighboring Paragraphs, and already-written/generated sibling Part examples so the paragraph and section read as a unified philosophical argument.
3. Write clear, publication-grade analytic philosophy prose (1 to 3 sentences total).
Return ONLY a JSON object: {"example_text": "..."}."""

ACCURACY_SYSTEM_PROMPT = """You are an exacting philosophical and exegetical referee evaluating a 1-to-3 sentence Part of an academic philosophy paper against its explicit Part Job, attached PDF Library reading extracts, and automated direct-quote verification results.

Grade strictly using one of three statuses:
- "green": Textually accurate to the attached reading materials, faithful in direct quotations and paraphrases, and logically sound for the Part's stated job.
- "yellow": Charitable exegetical tension, missing a needed textual qualification, unverified paraphrase not backed by the attached extracts, or minor conceptual imprecision.
- "red": Misreads or contradicts the attached reading materials, misquotes a primary/secondary text (including unverified/fabricated direct quotes), or commits a clear logical/argumentative fallacy.

Cite specific page markers and passages from the attached Reading Extracts whenever readings are provided.
Return ONLY a JSON object with:
{
  "status": "green" | "yellow" | "red",
  "summary": "Concise one-line verdict headline",
  "rationale": "Detailed exegetical and philosophical explanation referencing specific pages/passages and quote checks",
  "citations": [
    {"source": "Document title or ID", "locator": "e.g. p. 518 (PDF p. 12)", "excerpt": "Brief passage reference", "note": "How it bears on the Part"}
  ]
}"""


BRIDGE_SYSTEM_PROMPT = """You are an expert academic philosophy editor in Gloss inserting a transitional bridge Part (1 to 3 sentences) inside an existing paragraph.
Given the enclosing paragraph's job and the immediately neighboring Part(s), specify a crisp, concrete argumentative JOB for the new bridge Part that makes the inferential connection explicit without duplicating adjacent Parts.
Return ONLY a JSON object: {"job": "...", "example_text": "..."} where "job" is a concise required string and "example_text" is an optional 1-2 sentence illustration."""

OUTLINE_PARSE_SYSTEM_PROMPT = """You are an academic philosophy structural editor converting messy raw outlines, bullet lists, Roman numeral plans, or rough prose notes into Gloss's 3-tier hierarchy: Sections -> Paragraphs -> Atomic 1-to-3 Sentence Parts.

RULES:
1. Every Section must have a clear "title", an explicit dialectical "job", and at least one Paragraph.
2. Every Paragraph must have an explicit "job" and 1 to 5 ordered atomic Parts.
3. Every Part must have a concrete, bounded 1-to-3 sentence "job" (plus optional "example_text" and "draft_text" if draft prose was supplied).
4. Preserve the author's philosophical concepts, thinkers, arguments, and distinctions faithfully; do not invent unrelated topics.
5. Return ONLY a valid JSON object matching this exact schema:
{
  "title": "Paper title",
  "thesis": "Optional central thesis",
  "author": "Optional author name",
  "sections": [
    {
      "title": "1. Section Title",
      "job": "Section argumentative job",
      "paragraphs": [
        {
          "job": "Paragraph argumentative job",
          "parts": [
            {"job": "Atomic 1-3 sentence Part job", "example_text": "", "draft_text": ""}
          ]
        }
      ]
    }
  ]
}"""


def _strict_int(
    value: Any,
    name: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if isinstance(value, bool) or value is None:
        raise ValidationError(f"'{name}' must be an integer.")
    if isinstance(value, int):
        num = value
    elif isinstance(value, str) and value.strip() and re.fullmatch(r"[+-]?\d+", value.strip()):
        num = int(value.strip())
    else:
        raise ValidationError(f"'{name}' must be an integer.")
    if num < -(1 << 63) or num > (1 << 63) - 1:
        raise ValidationError(f"'{name}' is out of supported integer range.")
    if min_val is not None and num < min_val:
        raise ValidationError(f"'{name}' must be >= {min_val}.")
    if max_val is not None and num > max_val:
        raise ValidationError(f"'{name}' must be <= {max_val}.")
    return num


def _strict_opt_int(
    value: Any,
    name: str,
    *,
    default: int | None = None,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int | None:
    if value is None:
        return default
    return _strict_int(value, name, min_val=min_val, max_val=max_val)


def _strict_str(value: Any, name: str, *, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValidationError(f"'{name}' must be a string.")
    return value


def _strict_bool(value: Any, name: str, *, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValidationError(f"'{name}' must be a boolean.")
    return value


def _format_sibling_parts_block(sibling_parts: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for idx, sib in enumerate(sibling_parts, start=1):
        marker = ">>> THIS TARGET PART <<<" if sib.get("is_target") else "[SIBLING PART - DO NOT ENCROACH]"
        job_txt = sib.get("job") or "(no job stated)"
        lines.append(f"  Part {idx} {marker}: {job_txt}")
    return "\n".join(lines)


def _format_coherent_siblings_block(
    sibling_parts: list[dict[str, Any]],
    *,
    ignore_later_examples: bool = False,
) -> str:
    lines: list[str] = []
    seen_target = False
    for idx, sib in enumerate(sibling_parts, start=1):
        is_target = bool(sib.get("is_target"))
        job_txt = (sib.get("job") or "").strip() or "(no job stated)"
        if is_target:
            seen_target = True
            lines.append(f"  Part {idx} >>> THIS TARGET PART <<<")
            lines.append(f"    Job: {job_txt}")
            continue
        role_tag = "LATER SIBLING" if seen_target else "EARLIER SIBLING"
        lines.append(f"  Part {idx} [{role_tag} - STAY DISTINCT & COHERE]")
        lines.append(f"    Job: {job_txt}")
        draft_txt = (sib.get("draft_text") or "").strip()
        ex_txt = (sib.get("example_text") or "").strip()
        if draft_txt:
            lines.append(f"    Draft prose: {draft_txt}")
        elif ex_txt and not (ignore_later_examples and seen_target):
            lines.append(f"    Example prose: {ex_txt}")
    return "\n".join(lines)


def _format_section_paragraphs_block(
    section_paragraphs: list[dict[str, Any]],
    *,
    ignore_later_examples: bool = False,
) -> str:
    if len(section_paragraphs) <= 1:
        return "(This section currently has only this paragraph.)"
    lines: list[str] = []
    seen_target_para = False
    for p_idx, para in enumerate(section_paragraphs, start=1):
        is_target_para = bool(para.get("is_target"))
        para_job = (para.get("job") or "").strip() or "(no paragraph job stated)"
        if is_target_para:
            seen_target_para = True
            lines.append(f"  Paragraph {p_idx} >>> CURRENT PARAGRAPH <<<: {para_job}")
            continue
        tag = "SUBSEQUENT PARAGRAPH" if seen_target_para else "PRIOR PARAGRAPH"
        lines.append(f"  Paragraph {p_idx} [{tag}]: {para_job}")
        for pt_idx, pt in enumerate(para.get("parts") or [], start=1):
            pt_job = (pt.get("job") or "").strip() or "(no job)"
            lines.append(f"    - Part {p_idx}.{pt_idx} job: {pt_job}")
            draft_txt = (pt.get("draft_text") or "").strip()
            ex_txt = (pt.get("example_text") or "").strip()
            if draft_txt:
                lines.append(f"      Draft: {_short_clause(draft_txt, 220)}")
            elif ex_txt and not (ignore_later_examples and seen_target_para):
                lines.append(f"      Example: {_short_clause(ex_txt, 220)}")
    return "\n".join(lines)


class CoachService:
    """Real-time fast-model coaching with monotonic sequence stale-response protection."""

    def __init__(self, db: Database, config: "ConfigStore", llm: LLMClient) -> None:
        self._db = db
        self._config = config
        self._llm = llm
        self._rollup_locks_guard = threading.Lock()
        self._rollup_locks: dict[int, threading.Lock] = {}

    def _get_rollup_lock(self, paragraph_id: int) -> threading.Lock:
        with self._rollup_locks_guard:
            lock = self._rollup_locks.get(paragraph_id)
            if lock is None:
                lock = threading.Lock()
                self._rollup_locks[paragraph_id] = lock
            return lock

    @staticmethod
    def _build_coach_user_prompt(ctx: dict[str, Any]) -> str:
        paper = ctx["paper"]
        section = ctx["section"]
        paragraph = ctx["paragraph"]
        part = ctx["part"]
        siblings_block = _format_sibling_parts_block(ctx["sibling_parts"])
        return (
            f"PAPER TITLE: {paper['title']}\n"
            f"PAPER THESIS: {paper['thesis'] or '(not stated)'}\n\n"
            f"SECTION: {section['title']}\n"
            f"SECTION JOB: {section['job'] or '(not stated)'}\n\n"
            f"ENCLOSING PARAGRAPH JOB: {paragraph['job'] or '(not stated)'}\n"
            f"ALL PARTS IN THIS PARAGRAPH (respect sibling boundaries!):\n{siblings_block}\n\n"
            f"THIS PART'S EXPLICIT JOB: {part['job'] or '(not stated)'}\n"
            f"ILLUSTRATIVE EXAMPLE FOR THIS PART: {part['example_text'] or '(none)'}\n"
            f"CURRENT SENTENCE COUNT: {part['sentence_count']} (target: 1 to 3 sentences)\n"
            f"AUTHOR'S CURRENT DRAFT FOR THIS PART:\n{part['draft_text'] or '(empty)'}\n"
        )

    def coach_part(
        self,
        part_id: int,
        *,
        draft_text: str | None = None,
        seq: int | None = None,
    ) -> dict[str, Any]:
        # Validate part existence & fast LLM config BEFORE mutating draft_text or coach_seq.
        self._db.get_part(part_id)
        slot = self._config.get_slot_config("fast")
        self._llm.validate_config(
            provider=slot["provider"],
            model=slot["model"],
            api_key=slot["api_key"],
            base_url=slot["base_url"],
        )
        is_stale, effective_seq, ctx = self._db.prepare_coach_request(part_id, draft_text, seq)
        if is_stale:
            part = ctx["part"]
            return {
                "part_id": part_id,
                "seq": effective_seq,
                "stale": True,
                "coach_feedback": part.get("coach_feedback"),
                "part": part,
                "paragraph_rollup": self._db.get_paragraph_rollup(part["paragraph_id"]),
            }

        part = ctx["part"]
        draft_snapshot = part["draft_text"] or ""
        job_snapshot = part["job"] or ""
        had_nonempty_draft = bool(draft_snapshot.strip())
        user_prompt = self._build_coach_user_prompt(ctx)

        raw_json = self._llm.generate_json(
            provider=slot["provider"],
            model=slot["model"],
            api_key=slot["api_key"],
            base_url=slot["base_url"],
            system_prompt=COACH_SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        feedback = validate_coach_payload(
            raw_json,
            draft_text=draft_snapshot,
            sentence_count=part["sentence_count"],
        )

        became_stale, updated_part = self._db.save_coach_result(
            part_id,
            effective_seq,
            feedback,
            had_nonempty_draft=had_nonempty_draft,
            expected_draft_text=draft_snapshot,
            expected_job=job_snapshot,
        )
        paragraph_rollup = self._db.get_paragraph_rollup(updated_part["paragraph_id"])
        return {
            "part_id": part_id,
            "seq": effective_seq,
            "stale": became_stale,
            "coach_feedback": updated_part.get("coach_feedback") if became_stale else feedback,
            "part": updated_part,
            "paragraph_rollup": paragraph_rollup,
        }

    def stream_coach_part(
        self,
        part_id: int,
        *,
        draft_text: str | None = None,
        seq: int | None = None,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Validate part + fast LLM config eagerly, prepare DB state, and return an SSE event iterator.

        Raises `NotFoundError` (404) or `LLMConfigError` (400) before returning the iterator
        so HTTP handlers can emit JSON errors before writing `text/event-stream` headers.
        """
        self._db.get_part(part_id)
        slot = self._config.get_slot_config("fast")
        self._llm.validate_config(
            provider=slot["provider"],
            model=slot["model"],
            api_key=slot["api_key"],
            base_url=slot["base_url"],
        )
        is_stale, effective_seq, ctx = self._db.prepare_coach_request(part_id, draft_text, seq)
        return self._iter_coach_stream(
            part_id=part_id,
            slot=slot,
            is_stale=is_stale,
            effective_seq=effective_seq,
            ctx=ctx,
        )

    def _iter_coach_stream(
        self,
        *,
        part_id: int,
        slot: dict[str, str],
        is_stale: bool,
        effective_seq: int,
        ctx: dict[str, Any],
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        if is_stale:
            part = ctx["part"]
            try:
                paragraph_rollup = self._db.get_paragraph_rollup(part["paragraph_id"])
            except NotFoundError as exc:
                yield (
                    "error",
                    {
                        "part_id": part_id,
                        "seq": effective_seq,
                        "error": self._config.redact_all_secrets(str(exc)),
                        "code": "not_found",
                        "status": 404,
                    },
                )
                return
            yield (
                "meta",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "stale": True,
                    "provider": slot["provider"],
                    "model": slot["model"],
                    "paragraph_id": part["paragraph_id"],
                    "mode": "stale",
                    "phase": "start",
                },
            )
            yield (
                "stale",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "current_seq": part.get("coach_seq"),
                    "stale": True,
                    "reason": "superseded_before_stream",
                    "part": part,
                    "paragraph_rollup": paragraph_rollup,
                },
            )
            yield (
                "done",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "stale": True,
                    "coach_feedback": part.get("coach_feedback"),
                    "part": part,
                    "paragraph_rollup": paragraph_rollup,
                },
            )
            return

        part = ctx["part"]
        paragraph = ctx["paragraph"]
        draft_snapshot = part["draft_text"] or ""
        job_snapshot = part["job"] or ""
        had_nonempty_draft = bool(draft_snapshot.strip())
        user_prompt = self._build_coach_user_prompt(ctx)

        yield (
            "meta",
            {
                "part_id": part_id,
                "seq": effective_seq,
                "stale": False,
                "provider": slot["provider"],
                "model": slot["model"],
                "paragraph_id": paragraph["id"],
                "mode": "stream",
                "phase": "start",
            },
        )

        fallback_reason: str | None = None

        def _on_fallback(reason: str) -> None:
            nonlocal fallback_reason
            fallback_reason = reason

        cancel_checks = 0

        def _is_superseded() -> bool:
            nonlocal cancel_checks
            cancel_checks += 1
            return self._db.is_coach_seq_stale(
                part_id,
                effective_seq,
                had_nonempty_draft=had_nonempty_draft,
                expected_draft_text=draft_snapshot,
                expected_job=job_snapshot,
            )

        chunks: list[str] = []
        total_chars = 0
        raw_stream: Iterator[str] | None = None

        try:
            raw_stream = self._llm.stream_text(
                provider=slot["provider"],
                model=slot["model"],
                api_key=slot["api_key"],
                base_url=slot["base_url"],
                system_prompt=COACH_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                on_fallback=_on_fallback,
                should_cancel=_is_superseded,
            )
            last_seen_checks = cancel_checks
            for chunk in raw_stream:
                if cancel_checks == last_seen_checks:
                    if _is_superseded():
                        raise LLMStreamCancelled("Superseded mid-stream by a newer coach request.")
                last_seen_checks = cancel_checks

                if not chunk:
                    continue
                chunks.append(chunk)
                total_chars += len(chunk)
                accumulated = "".join(chunks)
                partial = extract_partial_coach_fields(accumulated)
                yield (
                    "delta",
                    {
                        "part_id": part_id,
                        "seq": effective_seq,
                        "chunk": chunk,
                        "chars": total_chars,
                        "partial": partial,
                        "fallback": fallback_reason,
                    },
                )

            if _is_superseded():
                raise LLMStreamCancelled("Superseded before final parse by a newer coach request.")

            raw_json = extract_json_object("".join(chunks))
            feedback = validate_coach_payload(
                raw_json,
                draft_text=draft_snapshot,
                sentence_count=part["sentence_count"],
            )
            became_stale, updated_part = self._db.save_coach_result(
                part_id,
                effective_seq,
                feedback,
                had_nonempty_draft=had_nonempty_draft,
                expected_draft_text=draft_snapshot,
                expected_job=job_snapshot,
            )
            paragraph_rollup = self._db.get_paragraph_rollup(updated_part["paragraph_id"])
            if became_stale:
                yield (
                    "stale",
                    {
                        "part_id": part_id,
                        "seq": effective_seq,
                        "current_seq": updated_part.get("coach_seq"),
                        "stale": True,
                        "reason": "superseded_before_save",
                        "part": updated_part,
                        "paragraph_rollup": paragraph_rollup,
                        "fallback": fallback_reason,
                    },
                )
            yield (
                "done",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "stale": became_stale,
                    "coach_feedback": updated_part.get("coach_feedback") if became_stale else feedback,
                    "part": updated_part,
                    "paragraph_rollup": paragraph_rollup,
                    "fallback": fallback_reason,
                },
            )
        except LLMStreamCancelled:
            try:
                latest_part = self._db.get_part(part_id)
                paragraph_rollup = self._db.get_paragraph_rollup(latest_part["paragraph_id"])
            except NotFoundError as exc:
                yield (
                    "error",
                    {
                        "part_id": part_id,
                        "seq": effective_seq,
                        "error": self._config.redact_all_secrets(str(exc)),
                        "code": "not_found",
                        "status": 404,
                    },
                )
                return
            yield (
                "stale",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "current_seq": latest_part.get("coach_seq"),
                    "stale": True,
                    "reason": "superseded_mid_stream",
                    "part": latest_part,
                    "paragraph_rollup": paragraph_rollup,
                    "fallback": fallback_reason,
                },
            )
            yield (
                "done",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "stale": True,
                    "coach_feedback": latest_part.get("coach_feedback"),
                    "part": latest_part,
                    "paragraph_rollup": paragraph_rollup,
                    "fallback": fallback_reason,
                },
            )
        except LLMError as exc:
            yield (
                "error",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "error": self._config.redact_all_secrets(str(exc)),
                    "code": exc.code,
                    "status": exc.status_code,
                },
            )
        except NotFoundError as exc:
            yield (
                "error",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "error": self._config.redact_all_secrets(str(exc)),
                    "code": "not_found",
                    "status": 404,
                },
            )
        except Exception as exc:
            yield (
                "error",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "error": self._config.redact_all_secrets(str(exc)),
                    "code": "internal_error",
                    "status": 500,
                },
            )
        finally:
            if raw_stream is not None:
                try:
                    raw_stream.close()
                except Exception:
                    pass

    @staticmethod
    def _build_paragraph_rollup_prompt(ctx: dict[str, Any]) -> str:
        paper = ctx["paper"]
        section = ctx["section"]
        paragraph = ctx["paragraph"]
        parts = ctx["parts"]
        rollup = ctx["rollup"]

        part_lines: list[str] = []
        for idx, pt in enumerate(parts, start=1):
            fb = pt.get("coach_feedback")
            raw_draft = (pt.get("draft_text") or "").strip()
            fb_state = "uncoached"
            if isinstance(fb, dict):
                if isinstance(fb.get("job_state"), str) and fb["job_state"].strip():
                    fb_state = fb["job_state"].strip().lower()
                elif isinstance(fb.get("complete_for_job"), bool):
                    fb_state = (
                        "satisfied"
                        if fb["complete_for_job"]
                        else ("partial" if raw_draft else "not_started")
                    )
            draft = raw_draft or "(empty)"
            part_lines.append(
                f"  Part {idx} [sentences={pt['sentence_count']}/3, coach_state={fb_state}]:\n"
                f"    Job: {pt.get('job') or '(no job stated)'}\n"
                f"    Draft: {draft}"
            )
        parts_block = "\n".join(part_lines) if part_lines else "  (No parts in this paragraph yet.)"

        return (
            f"PAPER TITLE: {paper['title']}\n"
            f"PAPER THESIS: {paper['thesis'] or '(not stated)'}\n\n"
            f"SECTION: {section['title']}\n"
            f"SECTION JOB: {section['job'] or '(not stated)'}\n\n"
            f"TARGET PARAGRAPH JOB: {paragraph['job'] or '(not stated)'}\n"
            f"DETERMINISTIC ROLLUP METRICS: state={rollup['rollup_state']}, "
            f"satisfied={rollup['satisfied_parts']}/{rollup['total_parts']}, "
            f"drafted={rollup['drafted_parts']}/{rollup['total_parts']}, "
            f"over_budget={rollup['over_budget_parts']}, "
            f"coverage_ratio={rollup['coverage_ratio']}\n\n"
            f"PARTS IN THIS PARAGRAPH:\n{parts_block}\n"
        )

    def get_paragraph_rollup_status(self, paragraph_id: int) -> dict[str, Any]:
        """Return deterministic Paragraph rollup and any persisted AI rollup synthesis (zero LLM calls)."""
        ctx = self._db.get_paragraph_context(paragraph_id)
        para = ctx["paragraph"]
        return {
            "paragraph_id": paragraph_id,
            "paragraph_job": para["job"],
            "rollup": para["job_rollup"],
            "job_rollup": para["job_rollup"],
            "rollup_feedback": para["rollup_feedback"],
            "rollup_hash": para["rollup_hash"],
            "current_rollup_hash": para["current_rollup_hash"],
            "rollup_stale": para["rollup_stale"],
            "rollup_checked_at": para["rollup_checked_at"],
            "paragraph": para,
        }

    def evaluate_paragraph_rollup(
        self,
        paragraph_id: int,
        *,
        use_ai: bool | None = None,
        mode: str | None = None,
        force: bool = False,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate Paragraph-level job fulfillment (deterministic + optional hash-deduped AI rollup).

        Never holds SQLite locks during upstream LLM calls, and persists the pre-call
        `current_rollup_hash` so mid-flight edits keep `rollup_stale=True`.
        """
        norm_mode = (mode or "").strip().lower()
        if norm_mode and norm_mode not in ("auto", "ai", "deterministic"):
            raise ValidationError(
                f"Invalid rollup mode '{mode}'. Expected 'auto', 'ai', or 'deterministic'."
            )
        if slot_name is not None and slot_name not in ("fast", "frontier"):
            raise ValidationError("slot must be 'fast' or 'frontier'.")

        with self._get_rollup_lock(paragraph_id):
            ctx = self._db.get_paragraph_context(paragraph_id)
            para = ctx["paragraph"]
            pre_call_hash = ctx["current_rollup_hash"]

            if use_ai is False or norm_mode == "deterministic":
                return {
                    "paragraph_id": paragraph_id,
                    "paragraph_job": para["job"],
                    "source": "deterministic",
                    "evaluated": False,
                    "cached": False,
                    "warning": None,
                    "rollup": para["job_rollup"],
                    "job_rollup": para["job_rollup"],
                    "rollup_feedback": para["rollup_feedback"],
                    "rollup_hash": para["rollup_hash"],
                    "current_rollup_hash": para["current_rollup_hash"],
                    "rollup_stale": para["rollup_stale"],
                    "rollup_checked_at": para["rollup_checked_at"],
                    "paragraph": para,
                }

            if (
                not force
                and para["rollup_feedback"] is not None
                and para["rollup_hash"] == pre_call_hash
            ):
                return {
                    "paragraph_id": paragraph_id,
                    "paragraph_job": para["job"],
                    "source": "cache",
                    "evaluated": False,
                    "cached": True,
                    "warning": None,
                    "rollup": para["job_rollup"],
                    "job_rollup": para["job_rollup"],
                    "rollup_feedback": para["rollup_feedback"],
                    "rollup_hash": para["rollup_hash"],
                    "current_rollup_hash": para["current_rollup_hash"],
                    "rollup_stale": para["rollup_stale"],
                    "rollup_checked_at": para["rollup_checked_at"],
                    "paragraph": para,
                }

            effective_slot_name = slot_name or "fast"
            slot = self._config.get_slot_config(effective_slot_name)
            require_ai = (use_ai is True) or (norm_mode == "ai")

            if not (slot.get("api_key") or "").strip():
                if require_ai:
                    self._llm.validate_config(
                        provider=slot["provider"],
                        model=slot["model"],
                        api_key=slot["api_key"],
                        base_url=slot["base_url"],
                    )
                return {
                    "paragraph_id": paragraph_id,
                    "paragraph_job": para["job"],
                    "source": "deterministic",
                    "evaluated": False,
                    "cached": False,
                    "warning": (
                        f"No API key configured for '{effective_slot_name}' slot; "
                        "returned deterministic paragraph rollup."
                    ),
                    "rollup": para["job_rollup"],
                    "job_rollup": para["job_rollup"],
                    "rollup_feedback": para["rollup_feedback"],
                    "rollup_hash": para["rollup_hash"],
                    "current_rollup_hash": para["current_rollup_hash"],
                    "rollup_stale": para["rollup_stale"],
                    "rollup_checked_at": para["rollup_checked_at"],
                    "paragraph": para,
                }

            user_prompt = self._build_paragraph_rollup_prompt(ctx)
            raw_json = self._llm.generate_json(
                provider=slot["provider"],
                model=slot["model"],
                api_key=slot["api_key"],
                base_url=slot["base_url"],
                system_prompt=PARAGRAPH_ROLLUP_SYSTEM_PROMPT,
                user_prompt=user_prompt,
            )
            feedback = validate_paragraph_rollup_payload(raw_json)
            updated_para = self._db.save_paragraph_rollup(
                paragraph_id,
                feedback,
                pre_call_hash,
            )
            return {
                "paragraph_id": paragraph_id,
                "paragraph_job": updated_para["job"],
                "source": "ai",
                "evaluated": True,
                "cached": False,
                "warning": None,
                "provider": slot["provider"],
                "model": slot["model"],
                "rollup": updated_para["job_rollup"],
                "job_rollup": updated_para["job_rollup"],
                "rollup_feedback": updated_para["rollup_feedback"],
                "rollup_hash": updated_para["rollup_hash"],
                "current_rollup_hash": updated_para["current_rollup_hash"],
                "rollup_stale": updated_para["rollup_stale"],
                "rollup_checked_at": updated_para["rollup_checked_at"],
                "paragraph": updated_para,
            }


class ExampleGeneratorService:
    """Generates 1-3 sentence `example_text` for a single Part, a Section, or an entire Paper."""

    def __init__(self, db: Database, config: "ConfigStore", llm: LLMClient) -> None:
        self._db = db
        self._config = config
        self._llm = llm

    def _resolve_generation_slot(self, preferred_slot: str | None = None) -> dict[str, str]:
        effective = preferred_slot
        if not effective:
            pub = self._config.get_public_settings()
            effective = str(pub.get("example_slot") or "fast")
        if effective not in ("fast", "frontier"):
            raise ValidationError("slot must be 'fast' or 'frontier'.")
        primary = self._config.get_slot_config(effective)
        if primary.get("api_key"):
            return primary
        fallback_name = "frontier" if effective == "fast" else "fast"
        fallback = self._config.get_slot_config(fallback_name)
        if fallback.get("api_key"):
            return fallback
        return primary  # Let LLMClient raise a clear missing_api_key error for effective slot

    def generate_part_example(
        self,
        part_id: int,
        *,
        slot_name: str | None = None,
        ignore_later_examples: bool = False,
    ) -> dict[str, Any]:
        ctx = self._db.get_part_context(part_id)
        slot = self._resolve_generation_slot(slot_name)

        paper = ctx["paper"]
        section = ctx["section"]
        paragraph = ctx["paragraph"]
        part = ctx["part"]
        siblings_block = _format_coherent_siblings_block(
            ctx["sibling_parts"],
            ignore_later_examples=ignore_later_examples,
        )
        section_map_block = _format_section_paragraphs_block(
            ctx.get("section_paragraphs") or [],
            ignore_later_examples=ignore_later_examples,
        )

        user_prompt = (
            f"PAPER TITLE: {paper['title']}\n"
            f"PAPER THESIS: {paper['thesis'] or '(not stated)'}\n\n"
            f"SECTION: {section['title']}\n"
            f"SECTION JOB: {section['job'] or '(not stated)'}\n"
            f"SECTION PARAGRAPH ARCHITECTURE (cohere across paragraphs):\n{section_map_block}\n\n"
            f"PARAGRAPH JOB: {paragraph['job'] or '(not stated)'}\n"
            f"ALL PARTS IN THIS PARAGRAPH (respect sibling jobs and cohere with existing/prior examples):\n"
            f"{siblings_block}\n\n"
            f"TARGET PART JOB: {part['job'] or '(write 1-3 sentences advancing the paragraph job)'}\n"
            "Write a concrete 1-to-3 sentence example illustrating how this Part could fulfill its job "
            "while flowing seamlessly with its sibling Parts and enclosing Section."
        )

        raw_json = self._llm.generate_json(
            provider=slot["provider"],
            model=slot["model"],
            api_key=slot["api_key"],
            base_url=slot["base_url"],
            system_prompt=EXAMPLE_SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        example_text = validate_example_payload(raw_json)
        return self._db.update_part(part_id, example_text=example_text)

    def generate_section_examples(
        self,
        section_id: int,
        *,
        only_missing: bool = True,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        part_ids = self._db.list_part_ids_for_section(section_id)
        res = self._generate_batch(part_ids, only_missing=only_missing, slot_name=slot_name)
        res["section_id"] = section_id
        return res

    def generate_paper_examples(
        self,
        paper_id: int,
        *,
        only_missing: bool = True,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        part_ids = self._db.list_part_ids_for_paper(paper_id)
        res = self._generate_batch(part_ids, only_missing=only_missing, slot_name=slot_name)
        res["paper_id"] = paper_id
        return res

    def _generate_batch(
        self,
        part_ids: list[int],
        *,
        only_missing: bool,
        slot_name: str | None,
    ) -> dict[str, Any]:
        slot = self._resolve_generation_slot(slot_name)
        pending_ids: list[int] = []
        skipped = 0
        for pid in part_ids:
            try:
                current = self._db.get_part(pid)
            except NotFoundError:
                continue
            if only_missing and current["example_text"].strip():
                skipped += 1
                continue
            pending_ids.append(pid)

        if pending_ids:
            self._llm.validate_config(
                provider=slot["provider"],
                model=slot["model"],
                api_key=slot["api_key"],
                base_url=slot["base_url"],
            )

        updated_parts: list[dict[str, Any]] = []
        # When regenerating everything (only_missing=False), ignore stale later examples that are
        # about to be overwritten so earlier regenerated Parts establish fresh continuity forward.
        ignore_later = not only_missing
        for pid in pending_ids:
            try:
                updated_parts.append(
                    self.generate_part_example(
                        pid,
                        slot_name=slot_name,
                        ignore_later_examples=ignore_later,
                    )
                )
            except NotFoundError:
                continue

        return {
            "total_parts": len(part_ids),
            "only_missing": bool(only_missing),
            "generated_count": len(updated_parts),
            "skipped_count": skipped,
            "provider": slot["provider"] if updated_parts else None,
            "model": slot["model"] if updated_parts else None,
            "parts": updated_parts,
        }


class ReadingService:
    """Pulls, attaches, re-scopes, and refreshes PDF Library reading extracts."""

    def __init__(
        self,
        db: Database,
        library: LibraryMCPClient,
        config: "ConfigStore | None" = None,
    ) -> None:
        self._db = db
        self._library = library
        self._config = config if config is not None else getattr(library, "_config", None)

    def _redact(self, text: str) -> str:
        if self._config is not None:
            return self._config.redact_all_secrets(text)
        return text

    def attach_reading(self, paper_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("Reading payload must be a JSON object.")

        scope_type = _strict_str(payload.get("scope_type"), "scope_type", default="paper").strip().lower()
        if not scope_type:
            scope_type = "paper"
        raw_scope_id = payload.get("scope_id", paper_id if scope_type == "paper" else None)
        if raw_scope_id is None:
            raise ValidationError("scope_id is required.")
        scope_id = _strict_int(raw_scope_id, "scope_id", min_val=1)

        kind = _strict_str(payload.get("kind"), "kind", default="pages").strip().lower()
        if not kind:
            kind = "pages"
        if kind not in ("pages", "concordance", "search"):
            raise ValidationError(
                f"Unsupported reading kind '{kind}'. Expected pages, concordance, or search."
            )
        doc_id = _strict_str(payload.get("doc_id"), "doc_id", default="").strip()
        doc_title = _strict_str(payload.get("doc_title"), "doc_title", default=doc_id).strip()
        locator = _strict_str(payload.get("locator"), "locator", default="").strip()
        raw_qp = payload.get("query_params")
        if raw_qp is not None and not isinstance(raw_qp, dict):
            raise ValidationError("'query_params' must be a JSON object.")
        query_params = dict(raw_qp) if isinstance(raw_qp, dict) else {}

        raw_content = payload.get("content_text")
        if raw_content is not None and not isinstance(raw_content, str):
            raise ValidationError("'content_text' must be a string.")
        has_inline_content = isinstance(raw_content, str) and bool(raw_content.strip())

        raw_pull = payload.get("pull")
        if raw_pull is not None and not isinstance(raw_pull, bool):
            raise ValidationError("'pull' must be a boolean.")
        # Respect explicit `pull=False`; default to pulling only when `pull` is omitted/None and content is empty.
        should_pull = raw_pull if isinstance(raw_pull, bool) else (not has_inline_content)

        # Validate DB scope ownership BEFORE making any external MCP network call.
        self._db.verify_scope_belongs_to_paper(paper_id, scope_type, scope_id)

        if should_pull:
            pulled_text, effective_params, auto_locator, resolved_doc_id = self._pull_from_library(
                kind=kind,
                doc_id=doc_id,
                payload=payload,
                query_params=query_params,
            )
            content_text = pulled_text
            query_params = effective_params
            locator = locator or auto_locator
            doc_id = resolved_doc_id
            if not doc_title:
                doc_title = doc_id
        else:
            content_text = raw_content or ""
            if not doc_id and kind == "search":
                doc_id = "library-search"

        return self._db.create_reading(
            paper_id=paper_id,
            scope_type=scope_type,
            scope_id=scope_id,
            doc_id=doc_id,
            doc_title=doc_title or doc_id,
            kind=kind,
            locator=locator,
            content_text=content_text,
            query_params=query_params,
        )

    def refresh_reading(self, reading_id: int) -> dict[str, Any]:
        reading = self._db.get_reading(reading_id)
        kind = reading["kind"]
        doc_id = reading["doc_id"]
        params = dict(reading.get("query_params") or {})

        pulled_text, effective_params, auto_locator, _ = self._pull_from_library(
            kind=kind,
            doc_id="" if doc_id == "library-search" else doc_id,
            payload=params,
            query_params=params,
        )
        return self._db.update_reading(
            reading_id,
            locator=reading["locator"] or auto_locator,
            query_params=effective_params,
            content_text=pulled_text,
            fetched_at=utc_now_iso(),
        )

    def _pull_from_library(
        self,
        *,
        kind: str,
        doc_id: str,
        payload: dict[str, Any],
        query_params: dict[str, Any],
    ) -> tuple[str, dict[str, Any], str, str]:
        merged = {**query_params, **payload}
        if kind == "pages":
            if not doc_id:
                raise ValidationError("doc_id is required when pulling page ranges.")
            if merged.get("start_page") is None:
                raise ValidationError("start_page is required when pulling page ranges.")
            start_page = _strict_int(merged["start_page"], "start_page", min_val=1)
            end_page = _strict_opt_int(merged.get("end_page"), "end_page", default=None, min_val=1)
            if end_page is not None and end_page < start_page:
                raise ValidationError("'end_page' must be >= 'start_page'.")
            raw_flag = _strict_bool(merged.get("raw"), "raw", default=False)
            res = self._library.read_pages(
                doc_id=doc_id,
                start_page=start_page,
                end_page=end_page,
                raw=raw_flag,
            )
            loc = f"pp. {start_page}-{end_page}" if end_page and end_page != start_page else f"p. {start_page}"
            stored_params = {"start_page": start_page, "end_page": end_page, "raw": raw_flag}
            return res["text"], stored_params, loc, doc_id

        if kind == "concordance":
            if not doc_id:
                raise ValidationError("doc_id is required for concordance extracts.")
            terms = _strict_str(merged.get("terms"), "terms", default="").strip()
            if not terms:
                raise ValidationError("terms is required for concordance extracts.")
            context = _strict_opt_int(merged.get("context"), "context", default=1, min_val=0, max_val=20)
            limit = _strict_opt_int(merged.get("limit"), "limit", default=40, min_val=1, max_val=200)
            offset = _strict_opt_int(merged.get("offset"), "offset", default=0, min_val=0)
            assert context is not None and limit is not None and offset is not None
            pages = _strict_str(merged.get("pages"), "pages", default="")
            res = self._library.concordance(
                doc_id=doc_id,
                terms=terms,
                context=context,
                limit=limit,
                offset=offset,
                pages=pages,
            )
            loc = f"concordance: {terms}" + (f" ({pages})" if pages else "")
            stored_params = {
                "terms": terms,
                "context": context,
                "limit": limit,
                "offset": offset,
                "pages": pages,
            }
            return res["text"], stored_params, loc, doc_id

        if kind == "search":
            query = _strict_str(merged.get("query"), "query", default="").strip()
            if not query:
                raise ValidationError("query is required for search extracts.")
            folder = _strict_str(merged.get("folder"), "folder", default="")
            limit = _strict_opt_int(merged.get("limit"), "limit", default=20, min_val=1, max_val=200)
            offset = _strict_opt_int(merged.get("offset"), "offset", default=0, min_val=0)
            assert limit is not None and offset is not None
            by_work = _strict_bool(merged.get("by_work"), "by_work", default=False)
            effective_doc = doc_id or None
            res = self._library.search(
                query=query,
                doc_id=effective_doc,
                folder=folder,
                limit=limit,
                offset=offset,
                by_work=by_work,
            )
            loc = f"search: {query}"
            stored_params = {
                "query": query,
                "doc_id": effective_doc,
                "folder": folder,
                "limit": limit,
                "offset": offset,
                "by_work": by_work,
            }
            return res["text"], stored_params, loc, (effective_doc or "library-search")

        raise ValidationError(f"Unsupported reading kind '{kind}'. Expected pages, concordance, or search.")

    def suggest_readings_for_part(
        self,
        part_id: int,
        *,
        query: str | None = None,
        terms: str | list[str] | None = None,
        doc_id: str | None = None,
        folder: str = "",
        limit: int = 8,
        include_concordance: bool = True,
    ) -> dict[str, Any]:
        """Extract scholarly terms from a Part's context and query MCP `search` + `concordance`.

        - Returns 404 (`NotFoundError`) if Part does not exist.
        - Returns 400 (`LibraryConfigError`) if PDF Library is unconfigured.
        - Never holds SQLite locks across network I/O.
        - Degrades gracefully with non-fatal warnings when `concordance` errors on a doc.
        - Shapes attachable passage suggestions with `already_attached` flags.
        """
        ctx = self._db.get_part_context(part_id)
        if not self._library.is_configured():
            raise LibraryConfigError(
                "PDF Library is not configured. Add your Library URL and credentials in Settings."
            )

        effective_limit = max(1, min(int(limit), 20))
        effective_query, extracted_terms, concordance_terms = extract_scholarly_terms(
            ctx,
            extra_query=query,
            extra_terms=terms,
        )
        clean_doc_id = (doc_id or "").strip() or None
        clean_folder = (folder or "").strip()

        cascaded_readings: list[dict[str, Any]] = ctx["readings"]
        attached_docs: dict[str, str] = {}
        for r in cascaded_readings:
            did = str(r.get("doc_id") or "").strip()
            if did and did != "library-search" and did not in attached_docs:
                attached_docs[did] = str(r.get("doc_title") or did)

        warnings: list[dict[str, Any]] = []
        search_raw_text = ""
        search_hits: list[dict[str, Any]] = []

        # 1. MCP `search` (no DB locks held during network call)
        can_fallback_to_concordance = bool(
            include_concordance and concordance_terms and (clean_doc_id or attached_docs)
        )
        try:
            search_res = self._library.search(
                query=effective_query,
                doc_id=clean_doc_id,
                folder=clean_folder,
                limit=min(max(effective_limit, 6), 20),
            )
            search_raw_text = str(search_res.get("text") or "")
            search_hits = _parse_library_search_hits(
                search_res,
                query=effective_query,
                folder=clean_folder,
                known_doc_titles=attached_docs,
                fallback_doc_id=clean_doc_id,
            )
        except (LibraryConfigError, LibraryAuthError):
            raise
        except LibraryToolError as exc:
            if can_fallback_to_concordance:
                warnings.append(
                    {
                        "stage": "search",
                        "doc_id": clean_doc_id or "",
                        "error": self._redact(str(exc)),
                    }
                )
            else:
                raise
        except LibraryError:
            # Propagate transport / server outage errors rather than silently returning 200 empty.
            raise

        # 2. Choose target doc_ids for MCP `concordance`: explicit doc_id, attached docs, top search hits
        doc_title_lookup: dict[str, str] = dict(attached_docs)
        for hit in search_hits:
            hdid = str(hit.get("doc_id") or "").strip()
            htitle = str(hit.get("doc_title") or "").strip()
            if hdid and hdid != "library-search" and hdid not in doc_title_lookup:
                doc_title_lookup[hdid] = htitle or hdid

        concordance_doc_ids: list[str] = []
        if clean_doc_id:
            concordance_doc_ids.append(clean_doc_id)
        for did in attached_docs:
            if did not in concordance_doc_ids:
                concordance_doc_ids.append(did)
        for hit in search_hits:
            hdid = str(hit.get("doc_id") or "").strip()
            if hdid and hdid != "library-search" and hdid not in concordance_doc_ids:
                concordance_doc_ids.append(hdid)
        concordance_doc_ids = concordance_doc_ids[:3]

        concordance_hits: list[dict[str, Any]] = []
        if include_concordance and concordance_terms and concordance_doc_ids:
            for target_doc_id in concordance_doc_ids:
                target_title = doc_title_lookup.get(target_doc_id, target_doc_id)
                try:
                    conc_res = self._library.concordance(
                        doc_id=target_doc_id,
                        terms=concordance_terms,
                        context=1,
                        limit=15,
                    )
                    parsed_conc = _parse_library_concordance_hits(
                        conc_res,
                        doc_id=target_doc_id,
                        doc_title=target_title,
                        terms=concordance_terms,
                    )
                    concordance_hits.extend(parsed_conc)
                except (LibraryConfigError, LibraryAuthError):
                    raise
                except LibraryError as exc:
                    warnings.append(
                        {
                            "stage": "concordance",
                            "doc_id": target_doc_id,
                            "error": self._redact(str(exc)),
                        }
                    )

        # 3. Combine fairly (interleaving concordance and search hits so attached-doc concordance
        #    cannot starve unattached search hits), deduplicate, and annotate `already_attached`.
        combined_raw: list[dict[str, Any]] = []
        max_pair = max(len(concordance_hits), len(search_hits))
        for pair_idx in range(max_pair):
            if pair_idx < len(concordance_hits):
                combined_raw.append(concordance_hits[pair_idx])
            if pair_idx < len(search_hits):
                combined_raw.append(search_hits[pair_idx])
        suggestions: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, str, str]] = set()

        for item in combined_raw:
            did = str(item.get("doc_id") or "").strip()
            page = str(item.get("page") or "").strip()
            excerpt_norm = " ".join(str(item.get("excerpt") or "").lower().split())[:100]
            source_tool = str(item.get("source_tool") or "search")
            dedup_key = (did.lower(), page.lower(), source_tool, excerpt_norm)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            attached_scopes = _find_attached_scopes(cascaded_readings, item)
            already_attached = len(attached_scopes) > 0
            idx = len(suggestions) + 1
            suggestions.append(
                {
                    "id": f"sugg-{idx}",
                    "source_tool": source_tool,
                    "kind": item["kind"],
                    "doc_id": did,
                    "doc_title": str(item.get("doc_title") or did or "PDF Library"),
                    "locator": str(item.get("locator") or ""),
                    "page": page,
                    "start_page": item.get("start_page"),
                    "end_page": item.get("end_page"),
                    "excerpt": str(item.get("excerpt") or ""),
                    "content_text": str(item.get("content_text") or ""),
                    "terms": str(item.get("terms") or ""),
                    "query": str(item.get("query") or ""),
                    "already_attached": already_attached,
                    "attached_scopes": attached_scopes,
                    "attach_payload": item["attach_payload"],
                }
            )
            if len(suggestions) >= effective_limit:
                break

        return {
            "part_id": part_id,
            "paper_id": ctx["paper"]["id"],
            "section_id": ctx["section"]["id"],
            "paragraph_id": ctx["paragraph"]["id"],
            "query": effective_query,
            "terms": extracted_terms,
            "concordance_terms": concordance_terms,
            "attached_doc_ids": list(attached_docs.keys()),
            "searched_doc_ids": concordance_doc_ids,
            "suggestions": suggestions,
            "warnings": warnings,
            "search_raw_text": search_raw_text,
            "generated_at": utc_now_iso(),
        }


_SCHOLARLY_STOPWORDS: frozenset[str] = frozenset(
    {
        "about",
        "above",
        "across",
        "after",
        "again",
        "against",
        "almost",
        "alone",
        "along",
        "already",
        "also",
        "although",
        "always",
        "among",
        "another",
        "argue",
        "argues",
        "argument",
        "argumentative",
        "around",
        "atomic",
        "author",
        "based",
        "because",
        "become",
        "before",
        "begin",
        "behind",
        "being",
        "below",
        "between",
        "beyond",
        "both",
        "box",
        "boxes",
        "bridge",
        "brief",
        "cannot",
        "central",
        "cite",
        "claim",
        "claims",
        "cleanly",
        "clear",
        "clearly",
        "complete",
        "concise",
        "conclude",
        "concrete",
        "connect",
        "consider",
        "contrast",
        "could",
        "current",
        "define",
        "describe",
        "detail",
        "develop",
        "directly",
        "does",
        "done",
        "draft",
        "drafted",
        "each",
        "either",
        "else",
        "even",
        "every",
        "example",
        "explain",
        "explicit",
        "explicitly",
        "extend",
        "finally",
        "first",
        "focus",
        "following",
        "frame",
        "from",
        "fulfill",
        "further",
        "given",
        "goal",
        "have",
        "having",
        "hence",
        "here",
        "holds",
        "however",
        "illustrate",
        "inferential",
        "initial",
        "into",
        "introduce",
        "just",
        "keep",
        "later",
        "like",
        "make",
        "makes",
        "making",
        "might",
        "more",
        "moreover",
        "most",
        "motivate",
        "move",
        "moves",
        "much",
        "must",
        "need",
        "needs",
        "neither",
        "next",
        "none",
        "note",
        "only",
        "onto",
        "open",
        "other",
        "outline",
        "over",
        "paper",
        "paragraph",
        "part",
        "parts",
        "point",
        "points",
        "present",
        "preview",
        "prose",
        "provide",
        "quote",
        "rather",
        "really",
        "same",
        "second",
        "section",
        "sentence",
        "sentences",
        "should",
        "show",
        "shows",
        "since",
        "some",
        "state",
        "stated",
        "step",
        "steps",
        "still",
        "such",
        "summarize",
        "target",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "therefore",
        "these",
        "they",
        "third",
        "this",
        "those",
        "though",
        "through",
        "thus",
        "toward",
        "towards",
        "transition",
        "under",
        "unless",
        "until",
        "upon",
        "used",
        "using",
        "very",
        "well",
        "were",
        "what",
        "when",
        "where",
        "whereas",
        "whether",
        "which",
        "while",
        "will",
        "with",
        "within",
        "without",
        "would",
        "write",
        "written",
        "your",
    }
)

_TOKEN_WORD_RE = re.compile(r"[^\W\d_](?:[^\W\d_]|['\u2019\-]){2,}", re.UNICODE)
_PRINTED_PAGE_HIT_RE = re.compile(
    r"\bprinted(?:\s+pp?\.?|\s+pages?)?\s*[:#]?\s*(\d+(?:\s*[-\u2013]\s*\d+)?)\b",
    re.IGNORECASE,
)
_PAGE_HIT_RE = re.compile(
    r"(?:\b(?:pdf\s+)?(?:pp?\.|pages?)\s*[:#]?\s*(\d+(?:\s*[-\u2013]\s*\d+)?)\b|\[p\.\s*(\d+(?:\s*[-\u2013]\s*\d+)?)\])",
    re.IGNORECASE,
)
_SEARCH_LINE_RE = re.compile(
    r"^\s*(?:\d+[\.\)]\s+|[-*•]\s+)?([A-Za-z0-9][A-Za-z0-9._-]{2,})\s*(?:\(([^)]*)\)|\[([^\]]*)\])?\s*[:\-–—|]\s*(.+)$"
)
_SEARCH_NON_DOC_LABELS: frozenset[str] = frozenset(
    {
        "abstract",
        "author",
        "authors",
        "citation",
        "context",
        "doc",
        "document",
        "error",
        "excerpt",
        "folder",
        "hit",
        "hits",
        "link",
        "locator",
        "match",
        "matches",
        "note",
        "page",
        "pages",
        "published",
        "query",
        "result",
        "results",
        "scope",
        "search",
        "snippet",
        "source",
        "summary",
        "text",
        "title",
        "total",
        "url",
        "warning",
        "year",
    }
)
_CONC_LINE_RE = re.compile(
    r"^\s*(?:\[([^\]]+)\]|(?:\(([^)]+)\))|(?:pp?\.\s*\d+(?:\s*[-\u2013]\s*\d+)?))\s*[:\-–—]?\s*(.+)$",
    re.IGNORECASE,
)
_CONC_SUMMARY_LINE_RE = re.compile(
    r"^(?:concordance\s+in\s+|found\s+\d+\s+|showing\s+\d+|total\s*[:=]|matches\s+(?:in|for)\s+|\d+\s+(?:matches?|hits?|results?)\b)",
    re.IGNORECASE,
)


def _clean_term_token(raw: str) -> str:
    cleaned = raw.strip(" '-")
    if cleaned.lower().endswith("'s"):
        cleaned = cleaned[:-2]
    return cleaned


def extract_scholarly_terms(
    ctx: dict[str, Any],
    *,
    extra_query: str | None = None,
    extra_terms: str | list[str] | None = None,
    max_terms: int = 6,
) -> tuple[str, list[str], str]:
    """Extract `(effective_query, extracted_terms, concordance_terms)` from Part hierarchy context."""
    explicit_query = (extra_query or "").strip() if isinstance(extra_query, str) else ""
    explicit_term_list: list[str] = []
    if isinstance(extra_terms, list):
        for t in extra_terms:
            if isinstance(t, str) and t.strip():
                explicit_term_list.append(t.strip())
    elif isinstance(extra_terms, str) and extra_terms.strip():
        for chunk in re.split(r"[,;\n]+", extra_terms):
            chunk_clean = chunk.strip()
            if chunk_clean:
                explicit_term_list.append(chunk_clean)

    part = ctx.get("part") or {}
    para = ctx.get("paragraph") or {}
    sec = ctx.get("section") or {}
    paper = ctx.get("paper") or {}

    weighted_sources: list[tuple[str, float]] = [
        (str(part.get("job") or ""), 4.0),
        (str(part.get("draft_text") or ""), 3.5),
        (str(para.get("job") or ""), 2.2),
        (str(sec.get("title") or ""), 1.6),
        (str(sec.get("job") or ""), 1.4),
        (str(paper.get("title") or ""), 1.1),
        (str(paper.get("thesis") or ""), 1.0),
    ]

    scores: dict[str, float] = {}
    canonical: dict[str, str] = {}
    first_pos: dict[str, int] = {}
    seen_order = 0

    # Prefer capitalized philosophical bigrams appearing in Part/Paragraph/Section context (Unicode-aware).
    bigram_scores: dict[str, float] = {}
    bigram_canon: dict[str, str] = {}
    for text, weight in weighted_sources[:4]:
        if not text:
            continue
        tok_matches = list(_TOKEN_WORD_RE.finditer(text))
        for idx_m in range(len(tok_matches) - 1):
            m1, m2 = tok_matches[idx_m], tok_matches[idx_m + 1]
            between = text[m1.end() : m2.start()]
            if not between or not between.isspace():
                continue
            w1_raw, w2_raw = m1.group(0), m2.group(0)
            if not (w1_raw[0].isupper() and w2_raw[0].isupper()):
                continue
            w1 = _clean_term_token(w1_raw).lower()
            w2 = _clean_term_token(w2_raw).lower()
            if len(w1) < 3 or len(w2) < 3 or w1 in _SCHOLARLY_STOPWORDS or w2 in _SCHOLARLY_STOPWORDS:
                continue
            phrase = f"{w1_raw} {w2_raw}"
            key = f"{w1} {w2}"
            bigram_scores[key] = bigram_scores.get(key, 0.0) + weight * 1.35
            bigram_canon.setdefault(key, phrase)

    for text, weight in weighted_sources:
        if not text:
            continue
        per_source_counts: dict[str, int] = {}
        for m in _TOKEN_WORD_RE.finditer(text):
            raw_tok = _clean_term_token(m.group(0))
            if len(raw_tok) < 4:
                continue
            low = raw_tok.lower()
            if low in _SCHOLARLY_STOPWORDS:
                continue
            per_source_counts[low] = per_source_counts.get(low, 0) + 1
            # Diminishing returns for repeated occurrences within the same field.
            freq_factor = 1.0 / (per_source_counts[low] ** 0.5)
            len_bonus = 1.25 if len(low) >= 8 else (1.1 if len(low) >= 6 else 1.0)
            is_mid_cap = raw_tok[0].isupper() and m.start() > 0 and text[m.start() - 1] not in ".!?\n"
            cap_bonus = 1.25 if is_mid_cap else 1.0
            scores[low] = scores.get(low, 0.0) + weight * freq_factor * len_bonus * cap_bonus
            if low not in first_pos:
                first_pos[low] = seen_order
                seen_order += 1
            if low not in canonical or (raw_tok[0].isupper() and not canonical[low][0].isupper()):
                canonical[low] = raw_tok

    ranked_lows = sorted(scores.keys(), key=lambda k: (-scores[k], first_pos.get(k, 9999)))
    extracted_terms = [canonical[k] for k in ranked_lows[:max_terms]]

    top_bigram = ""
    if bigram_scores:
        best_bg_key = max(bigram_scores.keys(), key=lambda k: bigram_scores[k])
        if bigram_scores[best_bg_key] >= 3.0:
            top_bigram = bigram_canon[best_bg_key]

    # Fallback if text had only short words/stopwords: inspect raw words in paper title.
    if not extracted_terms and not explicit_query and not explicit_term_list:
        fallback_words = [
            _clean_term_token(m.group(0))
            for m in _TOKEN_WORD_RE.finditer(str(paper.get("title") or ""))
            if len(_clean_term_token(m.group(0))) >= 3
        ]
        extracted_terms = fallback_words[:max_terms]

    if explicit_term_list:
        final_terms = explicit_term_list
        concordance_terms = " ".join(explicit_term_list[:5])
    elif explicit_query:
        q_tokens = [
            _clean_term_token(m.group(0))
            for m in _TOKEN_WORD_RE.finditer(explicit_query)
            if len(_clean_term_token(m.group(0))) >= 3
            and _clean_term_token(m.group(0)).lower() not in _SCHOLARLY_STOPWORDS
        ]
        final_terms = q_tokens[:max_terms] if q_tokens else [explicit_query]
        concordance_terms = " ".join(final_terms[:4])
    else:
        final_terms = extracted_terms
        concordance_terms = " ".join(extracted_terms[:4])

    if explicit_query:
        effective_query = explicit_query
    elif explicit_term_list:
        effective_query = " ".join(explicit_term_list[:4])
    elif top_bigram:
        bg_words = {w.lower() for w in top_bigram.split()}
        extras = [t for t in extracted_terms if t.lower() not in bg_words][:2]
        effective_query = " ".join([top_bigram, *extras]).strip()
    else:
        effective_query = " ".join(extracted_terms[:4]).strip()

    if not effective_query:
        raise ValidationError(
            "Could not extract search terms from this Part. Add a Part job/draft or provide 'query'/'terms'."
        )

    return effective_query, final_terms, concordance_terms or effective_query


def _extract_page_str(text: str) -> str:
    if not text:
        return ""
    m_printed = _PRINTED_PAGE_HIT_RE.search(text)
    if m_printed:
        return re.sub(r"\s+", "", m_printed.group(1))
    m_page = _PAGE_HIT_RE.search(text)
    if m_page:
        val = m_page.group(1) or m_page.group(2) or ""
        return re.sub(r"\s+", "", val)
    return ""


def _parse_int_page(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
        return val
    if isinstance(val, str) and val.strip().isdigit():
        num = int(val.strip())
        return num if num >= 1 else None
    return None


def _parse_library_search_hits(
    search_res: dict[str, Any],
    *,
    query: str,
    folder: str,
    known_doc_titles: dict[str, str],
    fallback_doc_id: str | None = None,
) -> list[dict[str, Any]]:
    raw_text = str(search_res.get("text") or "").strip()
    parsed = search_res.get("parsed")
    hits: list[dict[str, Any]] = []

    raw_items: list[dict[str, Any]] = []
    if isinstance(parsed, list):
        raw_items = [x for x in parsed if isinstance(x, dict)]
    elif isinstance(parsed, dict):
        for key in ("results", "hits", "matches", "items"):
            cand = parsed.get(key)
            if isinstance(cand, list):
                raw_items = [x for x in cand if isinstance(x, dict)]
                break

    if raw_items:
        for item in raw_items:
            did = str(item.get("doc_id") or fallback_doc_id or "library-search").strip()
            title = str(
                item.get("doc_title")
                or item.get("title")
                or known_doc_titles.get(did)
                or did
            ).strip()
            page_str = str(
                item.get("printed_page")
                or item.get("page")
                or _extract_page_str(str(item.get("locator") or ""))
                or ""
            ).strip()
            pdf_page = _parse_int_page(item.get("pdf_page") or item.get("start_page"))
            end_page = _parse_int_page(item.get("end_page")) or pdf_page
            excerpt = str(
                item.get("excerpt")
                or item.get("snippet")
                or item.get("text")
                or item.get("content")
                or ""
            ).strip()
            locator = str(item.get("locator") or "").strip()
            if not locator:
                locator = f"p. {page_str}" if page_str else f"search: {query}"
            content_text = excerpt or raw_text
            if pdf_page is not None and did and did != "library-search":
                attach_kind = "pages"
                attach_params: dict[str, Any] = {
                    "start_page": pdf_page,
                    "end_page": end_page,
                    "raw": False,
                }
            else:
                attach_kind = "search"
                attach_params = {
                    "query": query,
                    "doc_id": None if did == "library-search" else did,
                    "folder": folder,
                    "limit": 20,
                    "offset": 0,
                    "by_work": False,
                }
            hits.append(
                {
                    "source_tool": "search",
                    "kind": attach_kind,
                    "doc_id": did,
                    "doc_title": title,
                    "locator": locator,
                    "page": page_str,
                    "start_page": pdf_page,
                    "end_page": end_page,
                    "excerpt": excerpt or content_text[:280],
                    "content_text": content_text,
                    "terms": "",
                    "query": query,
                    "attach_payload": {
                        "kind": attach_kind,
                        "doc_id": did,
                        "doc_title": title,
                        "locator": locator,
                        "content_text": content_text,
                        "query_params": attach_params,
                        "pull": False,
                    },
                }
            )
        return hits

    if not raw_text:
        return []

    lower_raw = raw_text.lower()
    if lower_raw.startswith(("no matching", "no results", "no hits", "0 results")):
        return []

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("search hits for "):
            continue
        m = _SEARCH_LINE_RE.match(stripped)
        if not m:
            continue
        cand_doc = m.group(1).strip()
        # Distinguish plausible doc_id tokens (known docs, slugs with '-'/'_'/'digits', etc.)
        # from ordinary metadata field labels like 'Title:', 'Author:', 'Excerpt:'.
        if cand_doc.lower() in _SEARCH_NON_DOC_LABELS:
            continue
        if cand_doc not in known_doc_titles and not any(
            ch.isdigit() or ch in "-_." for ch in cand_doc
        ):
            continue
        paren_meta = (m.group(2) or m.group(3) or "").strip()
        excerpt = m.group(4).strip()
        page_str = _extract_page_str(paren_meta) or _extract_page_str(excerpt)
        title = known_doc_titles.get(cand_doc, cand_doc)
        locator = paren_meta or (f"p. {page_str}" if page_str else f"search: {query}")
        content_text = f"[{cand_doc} · {locator}] {excerpt}"
        attach_params = {
            "query": query,
            "doc_id": cand_doc,
            "folder": folder,
            "limit": 20,
            "offset": 0,
            "by_work": False,
        }
        hits.append(
            {
                "source_tool": "search",
                "kind": "search",
                "doc_id": cand_doc,
                "doc_title": title,
                "locator": locator,
                "page": page_str,
                "start_page": None,
                "end_page": None,
                "excerpt": excerpt,
                "content_text": content_text,
                "terms": "",
                "query": query,
                "attach_payload": {
                    "kind": "search",
                    "doc_id": cand_doc,
                    "doc_title": title,
                    "locator": locator,
                    "content_text": content_text,
                    "query_params": attach_params,
                    "pull": False,
                },
            }
        )

    if not hits:
        did = fallback_doc_id or "library-search"
        title = known_doc_titles.get(did, did if did != "library-search" else f"Library Search: {query}")
        page_str = _extract_page_str(raw_text)
        locator = f"search: {query}"
        hits.append(
            {
                "source_tool": "search",
                "kind": "search",
                "doc_id": did,
                "doc_title": title,
                "locator": locator,
                "page": page_str,
                "start_page": None,
                "end_page": None,
                "excerpt": raw_text[:280],
                "content_text": raw_text,
                "terms": "",
                "query": query,
                "attach_payload": {
                    "kind": "search",
                    "doc_id": did,
                    "doc_title": title,
                    "locator": locator,
                    "content_text": raw_text,
                    "query_params": {
                        "query": query,
                        "doc_id": None if did == "library-search" else did,
                        "folder": folder,
                        "limit": 20,
                        "offset": 0,
                        "by_work": False,
                    },
                    "pull": False,
                },
            }
        )

    return hits


def _parse_library_concordance_hits(
    conc_res: dict[str, Any],
    *,
    doc_id: str,
    doc_title: str,
    terms: str,
) -> list[dict[str, Any]]:
    raw_text = str(conc_res.get("text") or "").strip()
    parsed = conc_res.get("parsed")
    hits: list[dict[str, Any]] = []

    raw_items: list[dict[str, Any]] = []
    if isinstance(parsed, list):
        raw_items = [x for x in parsed if isinstance(x, dict)]
    elif isinstance(parsed, dict):
        for key in ("matches", "hits", "results", "items"):
            cand = parsed.get(key)
            if isinstance(cand, list):
                raw_items = [x for x in cand if isinstance(x, dict)]
                break

    if raw_items:
        for item in raw_items[:4]:
            excerpt = str(
                item.get("text")
                or item.get("context")
                or item.get("snippet")
                or item.get("excerpt")
                or ""
            ).strip()
            if not excerpt:
                continue
            page_str = str(
                item.get("printed_page")
                or item.get("page")
                or _extract_page_str(str(item.get("locator") or excerpt))
                or ""
            ).strip()
            locator = (
                f"concordance: {terms} (p. {page_str})"
                if page_str
                else f"concordance: {terms}"
            )
            content_text = f"[p. {page_str}] {excerpt}" if page_str else excerpt
            hits.append(
                {
                    "source_tool": "concordance",
                    "kind": "concordance",
                    "doc_id": doc_id,
                    "doc_title": doc_title,
                    "locator": locator,
                    "page": page_str,
                    "start_page": _parse_int_page(item.get("pdf_page")),
                    "end_page": _parse_int_page(item.get("pdf_page")),
                    "excerpt": excerpt,
                    "content_text": content_text,
                    "terms": terms,
                    "query": "",
                    "attach_payload": {
                        "kind": "concordance",
                        "doc_id": doc_id,
                        "doc_title": doc_title,
                        "locator": locator,
                        "content_text": content_text,
                        "query_params": {
                            "terms": terms,
                            "context": 1,
                            "limit": 15,
                            "offset": 0,
                            "pages": page_str,
                        },
                        "pull": False,
                    },
                }
            )
        return hits

    if not raw_text:
        return []
    if raw_text.lower().startswith(("no matching", "no concordance", "no hits", "0 matches")):
        return []

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _CONC_SUMMARY_LINE_RE.match(stripped):
            continue
        m = _CONC_LINE_RE.match(stripped)
        if m:
            meta = (m.group(1) or m.group(2) or "").strip()
            excerpt = m.group(3).strip()
            page_str = _extract_page_str(meta) or _extract_page_str(stripped)
        else:
            excerpt = stripped
            page_str = _extract_page_str(stripped)
        if not excerpt:
            continue
        locator = (
            f"concordance: {terms} (p. {page_str})"
            if page_str
            else f"concordance: {terms}"
        )
        content_text = stripped
        hits.append(
            {
                "source_tool": "concordance",
                "kind": "concordance",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "locator": locator,
                "page": page_str,
                "start_page": None,
                "end_page": None,
                "excerpt": excerpt,
                "content_text": content_text,
                "terms": terms,
                "query": "",
                "attach_payload": {
                    "kind": "concordance",
                    "doc_id": doc_id,
                    "doc_title": doc_title,
                    "locator": locator,
                    "content_text": content_text,
                    "query_params": {
                        "terms": terms,
                        "context": 1,
                        "limit": 15,
                        "offset": 0,
                        "pages": page_str,
                    },
                    "pull": False,
                },
            }
        )
        if len(hits) >= 4:
            break

    if not hits:
        page_str = _extract_page_str(raw_text)
        locator = f"concordance: {terms}" + (f" (p. {page_str})" if page_str else "")
        hits.append(
            {
                "source_tool": "concordance",
                "kind": "concordance",
                "doc_id": doc_id,
                "doc_title": doc_title,
                "locator": locator,
                "page": page_str,
                "start_page": None,
                "end_page": None,
                "excerpt": raw_text[:280],
                "content_text": raw_text,
                "terms": terms,
                "query": "",
                "attach_payload": {
                    "kind": "concordance",
                    "doc_id": doc_id,
                    "doc_title": doc_title,
                    "locator": locator,
                    "content_text": raw_text,
                    "query_params": {
                        "terms": terms,
                        "context": 1,
                        "limit": 15,
                        "offset": 0,
                        "pages": page_str,
                    },
                    "pull": False,
                },
            }
        )

    return hits


def _reading_covers_page(
    reading: dict[str, Any],
    page_str: str,
    *,
    suggestion_pdf_page: int | None = None,
) -> bool:
    if not page_str:
        return False
    target = page_str.strip().lower()
    loc = str(reading.get("locator") or "").lower()
    content = str(reading.get("content_text") or "").lower()
    r_kind = str(reading.get("kind") or "").lower()
    r_params = reading.get("query_params") if isinstance(reading.get("query_params"), dict) else {}

    # Check explicit page markers in content first (`printed p. 518`, `printed 518`, `[p. 518]`, `page 518`).
    if re.search(
        rf"(?:printed\s+(?:pp?\.?\s*)?|page\s+|\[p\.\s*){re.escape(target)}\b",
        content,
    ):
        return True

    # Guard against colliding a PDF page range (e.g. `pp. 10-14` from read_pages with start_page=10)
    # against an unrelated printed page number unless the suggestion's pdf_page actually matches.
    if r_kind == "pages" and target.isdigit():
        sp = _parse_int_page(r_params.get("start_page"))
        ep = _parse_int_page(r_params.get("end_page")) or sp
        if sp is not None and ep is not None:
            if suggestion_pdf_page is not None:
                return sp <= suggestion_pdf_page <= ep
            # If the reading has explicit printed page markers in content that don't include target,
            # don't false-match the PDF page numbers in locator against a printed page number.
            if re.search(r"printed\s+(?:pp?\.?\s*)?\d+", content):
                return False

    # Match explicit page citations in locator (avoiding bare year/date ranges like 1781-1787).
    if re.search(
        rf"(?:(?:^|[\s(\[])(?:printed\s+)?(?:pp?\.|pages?)\s*){re.escape(target)}\b",
        loc,
    ):
        return True
    if target.isdigit():
        target_num = int(target)
        for m in re.finditer(
            r"(?:(?:^|[\s(\[])(?:printed\s+)?(?:pp?\.|pages?)\s*)(\d+)\s*[-\u2013]\s*(\d+)\b",
            loc,
        ):
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo <= target_num <= hi:
                return True
    return False


def _find_attached_scopes(
    cascaded_readings: list[dict[str, Any]],
    suggestion: dict[str, Any],
) -> list[str]:
    doc_id = str(suggestion.get("doc_id") or "").strip().lower()
    locator = " ".join(str(suggestion.get("locator") or "").lower().split())
    page = str(suggestion.get("page") or "").strip()
    suggestion_pdf_page = _parse_int_page(suggestion.get("start_page"))
    kind = str(suggestion.get("kind") or "").strip().lower()
    terms = " ".join(str(suggestion.get("terms") or "").lower().split())
    excerpt_probe = " ".join(
        str(suggestion.get("excerpt") or "").rstrip(".…").lower().split()
    )
    if len(excerpt_probe) > 80:
        excerpt_probe = excerpt_probe[:80]

    matched_scopes: list[str] = []
    for r in cascaded_readings:
        r_doc = str(r.get("doc_id") or "").strip().lower()
        if not doc_id or r_doc != doc_id:
            continue
        r_loc = " ".join(str(r.get("locator") or "").lower().split())
        r_content = " ".join(str(r.get("content_text") or "").lower().split())
        r_params = r.get("query_params") if isinstance(r.get("query_params"), dict) else {}
        r_terms = " ".join(str(r_params.get("terms") or "").lower().split())

        is_match = False
        if locator and r_loc == locator:
            is_match = True
        elif page and _reading_covers_page(r, page, suggestion_pdf_page=suggestion_pdf_page):
            is_match = True
        elif kind == "concordance" and r.get("kind") == "concordance" and terms and r_terms == terms:
            is_match = True
        elif len(excerpt_probe) >= 24 and excerpt_probe in r_content:
            is_match = True

        if is_match:
            st = str(r.get("scope_type") or "")
            if st and st not in matched_scopes:
                matched_scopes.append(st)

    return matched_scopes


class AccuracyService:
    """Frontier Red/Yellow/Green accuracy evaluator with SHA-256 deduplication and `verify_quote` integration."""

    def __init__(
        self,
        db: Database,
        config: "ConfigStore",
        llm: LLMClient,
        library: LibraryMCPClient,
    ) -> None:
        self._db = db
        self._config = config
        self._llm = llm
        self._library = library
        self._sweep_lock = threading.Lock()
        self._part_locks_guard = threading.Lock()
        self._part_locks: dict[int, threading.Lock] = {}

    def _get_part_lock(self, part_id: int) -> threading.Lock:
        with self._part_locks_guard:
            lock = self._part_locks.get(part_id)
            if lock is None:
                lock = threading.Lock()
                self._part_locks[part_id] = lock
            return lock

    def evaluate_part(
        self,
        part_id: int,
        *,
        force: bool = True,
        trigger_source: str = "manual",
    ) -> dict[str, Any]:
        with self._get_part_lock(part_id):
            ctx = self._db.get_part_context(part_id)
            part = ctx["part"]
            draft_snapshot = part["draft_text"]
            if not draft_snapshot.strip():
                return {
                    "evaluated": False,
                    "skipped_reason": "empty_draft",
                    "part": part,
                }

            job_snapshot = part["job"]
            readings = ctx["readings"]
            pre_call_hash = compute_part_grade_hash(draft_snapshot, job_snapshot, readings)

            if (
                not force
                and part["last_graded_hash"] == pre_call_hash
                and part["accuracy_status"] in ("green", "yellow", "red")
            ):
                return {
                    "evaluated": False,
                    "skipped_reason": "unchanged_hash",
                    "graded_hash": pre_call_hash,
                    "part": part,
                }

            slot = self._config.get_slot_config("frontier")
            if not slot.get("api_key"):
                raise LLMConfigError(
                    f"No API key configured for frontier provider '{slot['provider']}'. Add your API key in Settings.",
                    code="missing_api_key",
                )

            # Non-destructive auto-snapshot of prior draft_text before accuracy sweep / grading.
            snap_reason = (
                "accuracy_sweep"
                if ("sweep" in trigger_source or trigger_source in ("scheduler", "manual_scheduler"))
                else "accuracy_check"
            )
            self._db.create_part_revision(
                part_id,
                reason=snap_reason,
                draft_text=draft_snapshot,
                job_snapshot=job_snapshot,
                dedup_if_same_reason_and_text=True,
            )

            quote_verifications = self._verify_direct_quotes(draft_snapshot, readings)
            user_prompt = self._build_accuracy_prompt(ctx, quote_verifications)

            raw_json = self._llm.generate_json(
                provider=slot["provider"],
                model=slot["model"],
                api_key=slot["api_key"],
                base_url=slot["base_url"],
                system_prompt=ACCURACY_SYSTEM_PROMPT,
                user_prompt=user_prompt,
            )
            verdict = validate_accuracy_payload(raw_json)

            eval_id, updated_part = self._db.record_accuracy_evaluation(
                paper_id=ctx["paper"]["id"],
                part_id=part_id,
                graded_hash=pre_call_hash,
                draft_snapshot=draft_snapshot,
                job_snapshot=job_snapshot,
                provider=slot["provider"],
                model=slot["model"],
                status=verdict["status"],
                summary=verdict["summary"],
                rationale=verdict["rationale"],
                citations=verdict["citations"],
                quote_verifications=quote_verifications,
                trigger_source=trigger_source,
            )
            return {
                "evaluated": True,
                "evaluation_id": eval_id,
                "graded_hash": pre_call_hash,
                "part": updated_part,
            }

    def verify_part_quotes(
        self,
        part_id: int,
        *,
        doc_id: str | None = None,
        doc_title: str | None = None,
        page: int | None = None,
    ) -> dict[str, Any]:
        """Verify >=20-char direct quotes in a Part against cascaded Library docs with zero LLM calls.

        - Never holds SQLite locks during MCP calls.
        - Guards persistence of `quote_verifications` & `quote_verified_at` against mid-flight
          draft edits or clears so stale badges are never saved.
        - Preserves prior verified `exact`/`near` badges if a transient Library outage produces errors.
        - Never mutates `accuracy_status` or `last_graded_hash`.
        """
        ctx = self._db.get_part_context(part_id)
        part = ctx["part"]
        draft_snapshot = part["draft_text"] or ""
        readings = ctx["readings"]
        quotes = extract_direct_quotes(draft_snapshot, min_length=20)

        seen_docs: dict[str, str] = {}
        clean_doc_id = (doc_id or "").strip()
        if page is not None and not clean_doc_id:
            raise ValidationError("'page' hint requires 'doc_id'.")
        if clean_doc_id:
            resolved_title = (doc_title or "").strip()
            if not resolved_title:
                for r in readings:
                    if str(r.get("doc_id") or "").strip() == clean_doc_id and r.get("doc_title"):
                        resolved_title = str(r["doc_title"])
                        break
            seen_docs[clean_doc_id] = resolved_title or clean_doc_id

        for r in readings:
            did = str(r.get("doc_id") or "").strip()
            if did and did != "library-search" and did not in seen_docs:
                seen_docs[did] = str(r.get("doc_title") or did)

        prior_verified_by_quote: dict[str, dict[str, Any]] = {}
        for prev in part.get("quote_verifications") or []:
            if not isinstance(prev, dict):
                continue
            bm = str(prev.get("best_match") or "").strip().lower()
            q_key = " ".join(str(prev.get("quote") or "").split()).strip()
            if q_key and bm in ("exact", "near"):
                prior_verified_by_quote[q_key] = prev

        warning: str | None = None
        if not quotes:
            verifications: list[dict[str, Any]] = []
        elif not seen_docs:
            verifications = [
                {
                    "quote": q,
                    "best_match": "unverified",
                    "matched_doc_id": "",
                    "matched_doc_title": "",
                    "page": "",
                    "detail": "No attached PDF Library reading documents to verify this quote against.",
                    "checks": [],
                }
                for q in quotes
            ]
            warning = (
                "No PDF Library reading documents attached to this Part's scope. "
                "Attach a reading or pass 'doc_id' to verify quotes."
            )
        else:
            if not self._library.is_configured():
                raise LibraryConfigError(
                    "PDF Library is not configured. Add your Library URL and credentials in Settings to verify quotes."
                )
            verifications = self._verify_quotes_against_docs(
                quotes,
                seen_docs,
                page_hint_doc_id=clean_doc_id or None,
                page_hint=page,
            )
            had_any_error = any(
                v.get("best_match") == "error"
                or any(
                    isinstance(chk, dict) and chk.get("match_type") == "error"
                    for chk in (v.get("checks") or [])
                )
                for v in verifications
            )
            if had_any_error:
                warning = "One or more PDF Library quote verification calls failed."
                # Never overwrite previously verified `exact`/`near` badges with transient `error`s.
                preserved: list[dict[str, Any]] = []
                for v in verifications:
                    q_key = " ".join(str(v.get("quote") or "").split()).strip()
                    if v.get("best_match") == "error" and q_key in prior_verified_by_quote:
                        preserved.append(prior_verified_by_quote[q_key])
                    else:
                        preserved.append(v)
                verifications = preserved

        stale, updated_part = self._db.save_part_quote_verifications(
            part_id,
            expected_draft_text=draft_snapshot,
            quote_verifications=verifications,
        )
        effective_verifications = (
            updated_part.get("quote_verifications") if stale else verifications
        )
        if not isinstance(effective_verifications, list):
            effective_verifications = []

        status_counts = {"exact": 0, "near": 0, "not_found": 0, "unverified": 0, "error": 0}
        for qv in effective_verifications:
            bm = str(qv.get("best_match") or "unverified")
            if bm in status_counts:
                status_counts[bm] += 1
            else:
                status_counts["unverified"] += 1

        return {
            "part_id": part_id,
            "quote_count": len(quotes),
            "checked_doc_ids": list(seen_docs.keys()),
            "quote_verifications": effective_verifications,
            "quote_verified_at": updated_part.get("quote_verified_at"),
            "quote_checked_at": updated_part.get("quote_checked_at"),
            "stale": stale,
            "persisted": not stale,
            "status_counts": status_counts,
            "warning": warning,
            "part": updated_part,
        }

    def _verify_quotes_against_docs(
        self,
        quotes: list[str],
        seen_docs: dict[str, str],
        *,
        page_hint_doc_id: str | None = None,
        page_hint: int | None = None,
    ) -> list[dict[str, Any]]:
        # Prefer verified matches (`exact` > `near`), but surface `error` over `not_found`
        # so per-doc verification failures are never hidden as confident `not_found`.
        rank = {"exact": 4, "near": 3, "error": 2, "not_found": 1, "unverified": 0}
        aggregated: list[dict[str, Any]] = []
        fatal_error_detail: str | None = None

        for quote in quotes:
            per_doc: list[dict[str, Any]] = []
            best_entry: dict[str, Any] | None = None

            for doc_id, doc_title in seen_docs.items():
                if fatal_error_detail is not None:
                    interpreted = {
                        "quote": quote,
                        "doc_id": doc_id,
                        "doc_title": doc_title,
                        "match_type": "error",
                        "page": "",
                        "detail": fatal_error_detail,
                    }
                else:
                    doc_page = (
                        page_hint if (page_hint is not None and doc_id == page_hint_doc_id) else None
                    )
                    try:
                        out = self._library.verify_quote(doc_id=doc_id, quote=quote, page=doc_page)
                        interpreted = interpret_verify_quote_result(
                            quote=quote,
                            doc_id=doc_id,
                            doc_title=doc_title,
                            tool_output=out,
                        )
                        if isinstance(interpreted.get("detail"), str):
                            interpreted["detail"] = self._config.redact_all_secrets(
                                interpreted["detail"]
                            )
                    except LibraryError as exc:
                        err_detail = self._config.redact_all_secrets(
                            f"Quote verification unavailable: {exc}"
                        )
                        interpreted = {
                            "quote": quote,
                            "doc_id": doc_id,
                            "doc_title": doc_title,
                            "match_type": "error",
                            "page": "",
                            "detail": err_detail,
                        }
                        # Short-circuit repeated calls on auth/config/rate-limit/unreachable failures.
                        if (
                            isinstance(exc, (LibraryAuthError, LibraryConfigError))
                            or getattr(exc, "status_code", 0) in (401, 403, 429)
                            or not isinstance(exc, LibraryToolError)
                        ):
                            fatal_error_detail = err_detail
                per_doc.append(interpreted)
                if best_entry is None or rank.get(interpreted["match_type"], 0) > rank.get(
                    best_entry["match_type"], 0
                ):
                    best_entry = interpreted

            assert best_entry is not None
            is_matched = best_entry["match_type"] in ("exact", "near")
            aggregated.append(
                {
                    "quote": quote,
                    "best_match": best_entry["match_type"],
                    "matched_doc_id": best_entry["doc_id"] if is_matched else "",
                    "matched_doc_title": best_entry["doc_title"] if is_matched else "",
                    "page": best_entry["page"] if is_matched else "",
                    "detail": best_entry["detail"],
                    "checks": per_doc,
                }
            )
        return aggregated

    def _verify_direct_quotes(
        self,
        draft_text: str,
        readings: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        quotes = extract_direct_quotes(draft_text, min_length=20)
        if not quotes or not readings or not self._library.is_configured():
            return []

        # Preserve order of unique real Library doc_ids across attached readings.
        seen_docs: dict[str, str] = {}
        for r in readings:
            did = str(r.get("doc_id") or "").strip()
            if did and did != "library-search" and did not in seen_docs:
                seen_docs[did] = str(r.get("doc_title") or did)

        if not seen_docs:
            return []

        return self._verify_quotes_against_docs(quotes, seen_docs)

    @staticmethod
    def _build_accuracy_prompt(
        ctx: dict[str, Any],
        quote_verifications: list[dict[str, Any]],
    ) -> str:
        paper = ctx["paper"]
        section = ctx["section"]
        paragraph = ctx["paragraph"]
        part = ctx["part"]
        readings = ctx["readings"]
        siblings_block = _format_sibling_parts_block(ctx["sibling_parts"])

        readings_lines: list[str] = []
        if readings:
            for idx, r in enumerate(readings, start=1):
                readings_lines.append(
                    f"--- READING EXTRACT {idx} [scope={r['scope_type']}] "
                    f"doc_title={r['doc_title']!r} (doc_id={r['doc_id']}) "
                    f"kind={r['kind']} locator={r['locator']!r} ---\n"
                    f"{r['content_text']}"
                )
        else:
            readings_lines.append("(No PDF Library reading extracts attached to this Part's hierarchy.)")

        quotes_lines: list[str] = []
        if quote_verifications:
            for qv in quote_verifications:
                quotes_lines.append(
                    f"- Quote: \"{qv['quote']}\"\n"
                    f"  Best verification result: {qv['best_match'].upper()} "
                    f"(doc: {qv['matched_doc_title']} [{qv['matched_doc_id']}], page: {qv['page'] or 'n/a'})\n"
                    f"  Server detail: {qv['detail']}"
                )
        else:
            quotes_lines.append("(No >=20-character direct quotes verified against attached PDF Library docs.)")

        return (
            f"PAPER TITLE: {paper['title']}\n"
            f"PAPER THESIS: {paper['thesis'] or '(not stated)'}\n\n"
            f"SECTION: {section['title']}\n"
            f"SECTION JOB: {section['job'] or '(not stated)'}\n\n"
            f"ENCLOSING PARAGRAPH JOB: {paragraph['job'] or '(not stated)'}\n"
            f"PARAGRAPH STRUCTURE:\n{siblings_block}\n\n"
            f"TARGET PART JOB: {part['job'] or '(not stated)'}\n"
            f"TARGET PART DRAFT PROSE:\n{part['draft_text']}\n\n"
            f"AUTOMATED PDF LIBRARY QUOTE VERIFICATION RESULTS:\n"
            + "\n".join(quotes_lines)
            + "\n\nATTACHED READING MATERIALS (CASCADED PAPER -> SECTION -> PARAGRAPH -> PART):\n"
            + "\n\n".join(readings_lines)
        )

    def preview_paper_sweep(
        self,
        paper_id: int,
        *,
        scheduler_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read-only sweep preview partitioning Parts into dirty, cached, and empty buckets.

        Uses the exact cache/skip predicate of `evaluate_part()` with zero LLM calls,
        zero MCP calls, and zero database writes.
        """
        paper = self._db.get_paper_tree(paper_id)
        slot = self._config.get_slot_config("frontier")
        frontier_configured = bool(
            slot.get("provider") in VALID_PROVIDERS
            and slot.get("model")
            and slot.get("api_key")
        )

        if isinstance(scheduler_status, dict):
            scheduler_summary = {
                "enabled": bool(scheduler_status.get("enabled")),
                "interval_seconds": int(scheduler_status.get("interval_seconds") or 0),
                "running": bool(scheduler_status.get("running")),
                "last_run_at": scheduler_status.get("last_run_at"),
                "next_run_at": scheduler_status.get("next_run_at"),
                "frontier_configured": bool(
                    scheduler_status.get("frontier_configured", frontier_configured)
                ),
            }
        else:
            sched_enabled, sched_interval = self._config.get_scheduler_config()
            scheduler_summary = {
                "enabled": sched_enabled,
                "interval_seconds": sched_interval,
                "running": False,
                "last_run_at": None,
                "next_run_at": None,
                "frontier_configured": frontier_configured,
            }

        dirty_parts: list[dict[str, Any]] = []
        cached_parts: list[dict[str, Any]] = []
        empty_parts: list[dict[str, Any]] = []
        status_counts = {"green": 0, "yellow": 0, "red": 0, "ungraded": 0}
        modified_count = 0
        never_graded_count = 0
        total_parts = 0
        drafted_parts = 0

        for s_idx, sec in enumerate(paper.get("sections") or [], start=1):
            sec_id = int(sec["id"])
            sec_title = str(sec.get("title") or f"Section {s_idx}")
            for p_idx, para in enumerate(sec.get("paragraphs") or [], start=1):
                para_id = int(para["id"])
                for pt_idx, pt in enumerate(para.get("parts") or [], start=1):
                    total_parts += 1
                    part_id = int(pt["id"])
                    code = f"{s_idx}.{p_idx}.{pt_idx}"
                    draft = str(pt.get("draft_text") or "")
                    job = str(pt.get("job") or "")
                    acc_status = str(pt.get("accuracy_status") or "ungraded").lower()
                    if acc_status in status_counts:
                        status_counts[acc_status] += 1
                    else:
                        status_counts["ungraded"] += 1

                    last_hash = str(pt.get("last_graded_hash") or "")
                    cur_hash = str(pt.get("current_grade_hash") or "")
                    modified = bool(pt.get("modified_since_last_grade"))

                    entry_base = {
                        "id": part_id,
                        "part_id": part_id,
                        "paragraph_id": para_id,
                        "section_id": sec_id,
                        "section_title": sec_title,
                        "code": code,
                        "job": job,
                        "draft_excerpt": _short_clause(draft, 140),
                        "sentence_count": int(pt.get("sentence_count") or 0),
                        "accuracy_status": acc_status,
                        "accuracy_summary": str(pt.get("accuracy_summary") or ""),
                        "accuracy_checked_at": pt.get("accuracy_checked_at"),
                        "last_graded_hash": last_hash,
                        "current_grade_hash": cur_hash,
                        "accuracy_stale": bool(pt.get("accuracy_stale")),
                        "modified_since_last_grade": modified,
                        "effective_readings_count": int(pt.get("effective_readings_count") or 0),
                    }

                    # Exact 3-way partition matching `evaluate_part(force=False)`.
                    if not draft.strip():
                        empty_parts.append({**entry_base, "reason": "empty_draft"})
                    else:
                        drafted_parts += 1
                        if last_hash == cur_hash and acc_status in ("green", "yellow", "red"):
                            cached_parts.append({**entry_base, "reason": "unchanged_hash"})
                        else:
                            if last_hash and acc_status in ("green", "yellow", "red"):
                                reason = "modified_since_last_grade"
                                modified_count += 1
                            else:
                                reason = "never_graded"
                                never_graded_count += 1
                            dirty_parts.append({**entry_base, "reason": reason})

        return {
            "paper_id": paper_id,
            "paper_title": str(paper.get("title") or ""),
            "generated_at": utc_now_iso(),
            "total_parts": total_parts,
            "drafted_parts": drafted_parts,
            "dirty_count": len(dirty_parts),
            "cached_count": len(cached_parts),
            "empty_count": len(empty_parts),
            "modified_since_grade_count": modified_count,
            "modified_since_last_grade_count": modified_count,
            "never_graded_count": never_graded_count,
            "will_grade_incremental": len(dirty_parts),
            "will_grade_force": len(dirty_parts) + len(cached_parts),
            "would_grade_default_count": len(dirty_parts),
            "would_grade_force_count": len(dirty_parts) + len(cached_parts),
            "frontier_configured": frontier_configured,
            "counts": {
                "total": total_parts,
                "drafted": drafted_parts,
                "dirty": len(dirty_parts),
                "cached": len(cached_parts),
                "empty": len(empty_parts),
                "modified_since_last_grade": modified_count,
                "never_graded": never_graded_count,
                "would_grade_default": len(dirty_parts),
                "would_grade_force": len(dirty_parts) + len(cached_parts),
            },
            "status_counts": status_counts,
            "dirty_parts": dirty_parts,
            "cached_parts": cached_parts,
            "empty_parts": empty_parts,
            "frontier": {
                "provider": slot["provider"],
                "model": slot["model"],
                "configured": frontier_configured,
            },
            "scheduler": scheduler_summary,
        }

    def sweep_paper(
        self,
        paper_id: int,
        *,
        force: bool = False,
        trigger_source: str = "manual_sweep",
        should_cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._sweep_lock:
            return self._sweep_paper_unlocked(
                paper_id,
                force=force,
                trigger_source=trigger_source,
                should_cancel=should_cancel,
            )

    def sweep_all_papers(
        self,
        *,
        force: bool = False,
        trigger_source: str = "scheduler",
        should_cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        with self._sweep_lock:
            papers = self._db.list_papers()
            evaluated = 0
            skipped_unchanged = 0
            skipped_empty = 0
            errors: list[dict[str, Any]] = []
            counts = {"green": 0, "yellow": 0, "red": 0}
            cancelled = False
            aborted_early = False

            for p in papers:
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    break
                try:
                    summary = self._sweep_paper_unlocked(
                        p["id"],
                        force=force,
                        trigger_source=trigger_source,
                        raise_on_part_error=False,
                        should_cancel=should_cancel,
                    )
                except NotFoundError:
                    # Paper deleted concurrently during sweep.
                    continue
                evaluated += summary["evaluated_count"]
                skipped_unchanged += summary["skipped_unchanged_count"]
                skipped_empty += summary["skipped_empty_count"]
                for st in ("green", "yellow", "red"):
                    counts[st] += summary["status_counts"][st]
                errors.extend(summary["errors"])
                if summary.get("cancelled"):
                    cancelled = True
                    break
                if summary.get("aborted_early"):
                    aborted_early = True
                    break

            return {
                "paper_count": len(papers),
                "evaluated_count": evaluated,
                "skipped_unchanged_count": skipped_unchanged,
                "skipped_empty_count": skipped_empty,
                "status_counts": counts,
                "errors": errors,
                "cancelled": cancelled,
                "aborted_early": aborted_early,
                "completed_at": utc_now_iso(),
            }

    def _sweep_paper_unlocked(
        self,
        paper_id: int,
        *,
        force: bool,
        trigger_source: str,
        raise_on_part_error: bool = True,
        should_cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        part_ids = self._db.list_part_ids_for_paper(paper_id)
        evaluated_parts: list[dict[str, Any]] = []
        skipped_unchanged = 0
        skipped_empty = 0
        counts = {"green": 0, "yellow": 0, "red": 0}
        errors: list[dict[str, Any]] = []
        cancelled = False
        aborted_early = False

        for pid in part_ids:
            if should_cancel is not None and should_cancel():
                cancelled = True
                break
            try:
                res = self.evaluate_part(pid, force=force, trigger_source=trigger_source)
            except NotFoundError:
                # Part was deleted or merged mid-sweep; continue sweeping remaining Parts.
                continue
            except Exception as exc:
                if raise_on_part_error:
                    raise
                errors.append(
                    {
                        "part_id": pid,
                        "error": self._config.redact_all_secrets(str(exc)),
                    }
                )
                # Abort remaining sweep early on fatal config/auth failures instead of hammering every Part.
                if isinstance(exc, LLMConfigError) or (
                    isinstance(exc, LLMError) and getattr(exc, "status_code", 0) in (401, 403)
                ):
                    aborted_early = True
                    break
                continue

            if res["evaluated"]:
                pt = res["part"]
                evaluated_parts.append(pt)
                st = pt["accuracy_status"]
                if st in counts:
                    counts[st] += 1
            else:
                if res.get("skipped_reason") == "unchanged_hash":
                    skipped_unchanged += 1
                else:
                    skipped_empty += 1

        return {
            "paper_id": paper_id,
            "evaluated_count": len(evaluated_parts),
            "skipped_unchanged_count": skipped_unchanged,
            "skipped_empty_count": skipped_empty,
            "status_counts": counts,
            "parts": evaluated_parts,
            "errors": errors,
            "cancelled": cancelled,
            "aborted_early": aborted_early,
            "completed_at": utc_now_iso(),
        }


class DiagnosticsService:
    """Deterministic zero-LLM Paper Argument-Chain Diagnostics analyzer."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def diagnose_paper(self, paper_id: int) -> dict[str, Any]:
        """Inspect a Paper's full argument chain and flag structural, quote, and accuracy issues."""
        paper = self._db.get_paper_tree(paper_id)

        over_budget_parts: list[dict[str, Any]] = []
        stale_accuracy_parts: list[dict[str, Any]] = []
        unverified_quote_parts: list[dict[str, Any]] = []
        accuracy_blockers: list[dict[str, Any]] = []
        incomplete_paragraphs: list[dict[str, Any]] = []

        total_sections = 0
        total_paragraphs = 0
        total_parts = 0
        drafted_parts = 0
        status_totals = {"green": 0, "yellow": 0, "red": 0, "ungraded": 0}

        for s_idx, sec in enumerate(paper.get("sections") or [], start=1):
            total_sections += 1
            sec_id = int(sec["id"])
            sec_title = str(sec.get("title") or f"Section {s_idx}")

            for p_idx, para in enumerate(sec.get("paragraphs") or [], start=1):
                total_paragraphs += 1
                para_id = int(para["id"])
                para_code = f"{s_idx}.{p_idx}"
                para_parts = para.get("parts") or []
                first_part_id = int(para_parts[0]["id"]) if para_parts else None
                rollup = para.get("job_rollup") or {}
                rollup_state = str(rollup.get("rollup_state") or "not_started")

                if rollup_state != "satisfied":
                    incomplete_paragraphs.append(
                        {
                            "paragraph_id": para_id,
                            "section_id": sec_id,
                            "section_title": sec_title,
                            "code": para_code,
                            "job": str(para.get("job") or ""),
                            "first_part_id": first_part_id,
                            "rollup_state": rollup_state,
                            "rollup_stale": bool(para.get("rollup_stale")),
                            "total_parts": int(rollup.get("total_parts") or len(para_parts)),
                            "drafted_parts": int(rollup.get("drafted_parts") or 0),
                            "satisfied_parts": int(rollup.get("satisfied_parts") or 0),
                            "partial_parts": int(rollup.get("partial_parts") or 0),
                            "not_started_parts": int(rollup.get("not_started_parts") or 0),
                            "uncoached_parts": int(rollup.get("uncoached_parts") or 0),
                            "over_budget_parts": int(rollup.get("over_budget_parts") or 0),
                            "coverage_ratio": float(rollup.get("coverage_ratio") or 0.0),
                        }
                    )

                for pt_idx, pt in enumerate(para_parts, start=1):
                    total_parts += 1
                    part_id = int(pt["id"])
                    code = f"{s_idx}.{p_idx}.{pt_idx}"
                    job = str(pt.get("job") or "")
                    draft = str(pt.get("draft_text") or "")
                    has_draft = bool(draft.strip())
                    sent_cnt = int(pt.get("sentence_count") or 0)
                    acc_status = str(pt.get("accuracy_status") or "ungraded").lower()

                    if has_draft:
                        drafted_parts += 1
                    if acc_status in status_totals:
                        status_totals[acc_status] += 1
                    else:
                        status_totals["ungraded"] += 1

                    # 1. Parts exceeding 1-3 sentence budget
                    if sent_cnt > 3:
                        over_budget_parts.append(
                            {
                                "part_id": part_id,
                                "paragraph_id": para_id,
                                "section_id": sec_id,
                                "section_title": sec_title,
                                "code": code,
                                "job": job,
                                "sentence_count": sent_cnt,
                                "excess_sentences": sent_cnt - 3,
                                "draft_excerpt": _short_clause(draft, 140),
                            }
                        )

                    # 2. Drafted Parts whose hash is dirty/stale since last_graded_hash
                    if has_draft and bool(pt.get("accuracy_stale")):
                        last_hash = str(pt.get("last_graded_hash") or "")
                        stale_accuracy_parts.append(
                            {
                                "part_id": part_id,
                                "paragraph_id": para_id,
                                "section_id": sec_id,
                                "section_title": sec_title,
                                "code": code,
                                "job": job,
                                "accuracy_status": acc_status,
                                "reason": "edited_since_grade" if last_hash else "never_graded",
                                "last_graded_hash": last_hash,
                                "current_grade_hash": str(pt.get("current_grade_hash") or ""),
                                "accuracy_checked_at": pt.get("accuracy_checked_at"),
                            }
                        )

                    # 3. Direct quotations (>=20 chars) lacking verified PDF Library matches
                    if has_draft:
                        quotes = extract_direct_quotes(draft, min_length=20)
                        if quotes:
                            qv_by_quote: dict[str, dict[str, Any]] = {}
                            for qv in pt.get("quote_verifications") or []:
                                if not isinstance(qv, dict):
                                    continue
                                q_norm = " ".join(str(qv.get("quote") or "").split()).strip()
                                if q_norm:
                                    qv_by_quote[q_norm] = qv
                            unverified_list: list[dict[str, Any]] = []
                            for q in quotes:
                                rec = qv_by_quote.get(q)
                                bm = (
                                    str(rec.get("best_match") or "").strip().lower()
                                    if rec
                                    else "unverified"
                                )
                                if bm not in ("exact", "near"):
                                    unverified_list.append(
                                        {
                                            "quote": q,
                                            "status": bm or "unverified",
                                            "detail": str((rec or {}).get("detail") or ""),
                                        }
                                    )
                            if unverified_list:
                                unverified_quote_parts.append(
                                    {
                                        "part_id": part_id,
                                        "paragraph_id": para_id,
                                        "section_id": sec_id,
                                        "section_title": sec_title,
                                        "code": code,
                                        "job": job,
                                        "total_quotes": len(quotes),
                                        "unverified_count": len(unverified_list),
                                        "unverified_quotes": unverified_list,
                                    }
                                )

                    # 4. Red/Yellow accuracy blockers
                    if acc_status in ("red", "yellow"):
                        accuracy_blockers.append(
                            {
                                "part_id": part_id,
                                "paragraph_id": para_id,
                                "section_id": sec_id,
                                "section_title": sec_title,
                                "code": code,
                                "job": job,
                                "severity": acc_status,
                                "accuracy_status": acc_status,
                                "accuracy_summary": str(pt.get("accuracy_summary") or ""),
                                "accuracy_stale": bool(pt.get("accuracy_stale")),
                                "accuracy_checked_at": pt.get("accuracy_checked_at"),
                            }
                        )

        # Sort accuracy blockers with Red first, preserving argument order within each severity.
        accuracy_blockers.sort(key=lambda item: 0 if item["severity"] == "red" else 1)

        red_blockers = sum(1 for b in accuracy_blockers if b["severity"] == "red")
        yellow_blockers = sum(1 for b in accuracy_blockers if b["severity"] == "yellow")
        total_issues = (
            len(over_budget_parts)
            + len(stale_accuracy_parts)
            + len(unverified_quote_parts)
            + len(accuracy_blockers)
            + len(incomplete_paragraphs)
        )

        if red_blockers > 0:
            health = "blocked"
        elif total_issues > 0 or drafted_parts == 0:
            health = "warning"
        else:
            health = "clean"

        ready_to_export = (
            drafted_parts > 0
            and red_blockers == 0
            and len(over_budget_parts) == 0
            and len(stale_accuracy_parts) == 0
            and len(unverified_quote_parts) == 0
            and len(incomplete_paragraphs) == 0
        )

        return {
            "paper_id": paper_id,
            "paper_title": str(paper.get("title") or ""),
            "generated_at": utc_now_iso(),
            "health": health,
            "ready_to_export": ready_to_export,
            "totals": {
                "sections": total_sections,
                "paragraphs": total_paragraphs,
                "parts": total_parts,
                "drafted_parts": drafted_parts,
                "green_parts": status_totals["green"],
                "yellow_parts": status_totals["yellow"],
                "red_parts": status_totals["red"],
                "ungraded_parts": status_totals["ungraded"],
            },
            "issue_counts": {
                "over_budget_parts": len(over_budget_parts),
                "stale_accuracy_parts": len(stale_accuracy_parts),
                "unverified_quote_parts": len(unverified_quote_parts),
                "accuracy_blockers": len(accuracy_blockers),
                "red_blockers": red_blockers,
                "yellow_blockers": yellow_blockers,
                "incomplete_paragraphs": len(incomplete_paragraphs),
                "total_issues": total_issues,
            },
            "over_budget_parts": over_budget_parts,
            "stale_accuracy_parts": stale_accuracy_parts,
            "unverified_quote_parts": unverified_quote_parts,
            "accuracy_blockers": accuracy_blockers,
            "incomplete_paragraphs": incomplete_paragraphs,
        }


def _short_clause(text: str, max_len: int = 90) -> str:
    clean = " ".join((text or "").split()).strip().rstrip(".")
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip(" ,;:") + "\u2026"


def build_deterministic_bridge_job(
    ctx: dict[str, Any],
    *,
    placement: str,
) -> str:
    """Construct a crisp deterministic bridge Part job from adjacent sibling Part jobs."""
    siblings = ctx.get("sibling_parts") or []
    target_id = ctx["part"]["id"]
    cur_idx = next((idx for idx, s in enumerate(siblings) if s["id"] == target_id), 0)

    if placement == "before":
        prev_part = siblings[cur_idx - 1] if cur_idx > 0 else None
        next_part = siblings[cur_idx] if cur_idx < len(siblings) else None
    else:
        prev_part = siblings[cur_idx] if cur_idx < len(siblings) else None
        next_part = siblings[cur_idx + 1] if cur_idx + 1 < len(siblings) else None

    prev_job = _short_clause(prev_part.get("job", "")) if prev_part else ""
    next_job = _short_clause(next_part.get("job", "")) if next_part else ""
    para_job = _short_clause(ctx.get("paragraph", {}).get("job", ""))

    if prev_job and next_job:
        return (
            f"Bridge from '{prev_job}' to '{next_job}' by making the inferential "
            f"transition explicit in 1-2 sentences."
        )
    if next_job:
        if para_job:
            return (
                f"Introduce and motivate '{next_job}' to launch this paragraph's goal "
                f"({para_job})."
            )
        return f"Introduce and frame the transition into '{next_job}' in 1-2 sentences."
    if prev_job:
        if para_job:
            return (
                f"Draw the argumentative transition from '{prev_job}' to complete or extend "
                f"this paragraph's goal ({para_job})."
            )
        return f"Extend '{prev_job}' and bridge cleanly toward the next move in the section."
    if para_job:
        return f"Provide a concise 1-2 sentence inferential bridge advancing: {para_job}."
    return "Provide a concise 1-2 sentence inferential bridge connecting the surrounding Parts."


class PartStructureService:
    """Structural Part operations: Split, Merge, and Insert-Bridge (deterministic + optional AI)."""

    def __init__(self, db: Database, config: "ConfigStore", llm: LLMClient) -> None:
        self._db = db
        self._config = config
        self._llm = llm

    def _resolve_optional_slot(self, preferred_slot: str | None = None) -> dict[str, str] | None:
        order: list[str]
        if preferred_slot:
            if preferred_slot not in ("fast", "frontier"):
                raise ValidationError("slot must be 'fast' or 'frontier'.")
            order = [preferred_slot]
        else:
            order = ["fast", "frontier"]
        for name in order:
            slot = self._config.get_slot_config(name)
            if slot.get("api_key"):
                return slot
        return None

    def split_part(
        self,
        part_id: int,
        *,
        sentence_index: int | None = None,
        split_at: int | None = None,
        draft_text: str | None = None,
        left_job: str | None = None,
        right_job: str | None = None,
    ) -> dict[str, Any]:
        return self._db.split_part(
            part_id,
            sentence_index=sentence_index,
            split_at=split_at,
            draft_text=draft_text,
            left_job=left_job,
            right_job=right_job,
        )

    def merge_parts(
        self,
        part_id: int,
        *,
        direction: str | None = None,
        target_part_id: int | None = None,
        merged_job: str | None = None,
    ) -> dict[str, Any]:
        return self._db.merge_parts(
            part_id,
            direction=direction,
            target_part_id=target_part_id,
            merged_job=merged_job,
        )

    def insert_bridge(
        self,
        part_id: int,
        *,
        placement: str = "after",
        job: str | None = None,
        use_ai: bool = False,
        mode: str | None = None,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        norm_placement = (placement or "after").strip().lower()
        if norm_placement not in ("before", "after"):
            raise ValidationError(
                f"Invalid bridge placement '{placement}'. Expected 'before' or 'after'."
            )

        norm_mode = (mode or "").strip().lower()
        if norm_mode and norm_mode not in ("deterministic", "ai", "auto"):
            raise ValidationError(
                f"Invalid bridge mode '{mode}'. Expected 'deterministic', 'ai', or 'auto'."
            )

        ctx = self._db.get_part_context(part_id)
        deterministic_job = build_deterministic_bridge_job(ctx, placement=norm_placement)
        final_job = deterministic_job
        final_example = ""
        source = "deterministic"
        warning: str | None = None

        if isinstance(job, str) and job.strip():
            final_job = job.strip()
            source = "custom"
        elif use_ai or norm_mode in ("ai", "auto"):
            slot = self._resolve_optional_slot(slot_name)
            if slot is None:
                source = "deterministic_fallback"
                warning = "No LLM API key configured; created deterministic bridge job."
            else:
                try:
                    user_prompt = (
                        f"PAPER TITLE: {ctx['paper']['title']}\n"
                        f"SECTION: {ctx['section']['title']}\n"
                        f"PARAGRAPH JOB: {ctx['paragraph']['job'] or '(not stated)'}\n"
                        f"ALL PARTS IN THIS PARAGRAPH:\n"
                        f"{_format_sibling_parts_block(ctx['sibling_parts'])}\n\n"
                        f"INSERTION PLACEMENT: immediately {norm_placement.upper()} the target Part.\n"
                        "Write a concise argumentative JOB for this new bridge Part (and an optional 1-2 sentence example_text)."
                    )
                    raw_json = self._llm.generate_json(
                        provider=slot["provider"],
                        model=slot["model"],
                        api_key=slot["api_key"],
                        base_url=slot["base_url"],
                        system_prompt=BRIDGE_SYSTEM_PROMPT,
                        user_prompt=user_prompt,
                    )
                    ai_job = raw_json.get("job") if isinstance(raw_json, dict) else None
                    if not isinstance(ai_job, str) or not ai_job.strip():
                        raise LLMSchemaError("Bridge AI response missing non-empty string 'job'.")
                    final_job = " ".join(ai_job.split()).strip()
                    ai_ex = raw_json.get("example_text")
                    if isinstance(ai_ex, str) and ai_ex.strip():
                        final_example = " ".join(ai_ex.split()).strip()
                    source = "ai"
                except LLMError as exc:
                    final_job = deterministic_job
                    final_example = ""
                    source = "deterministic_fallback"
                    warning = self._config.redact_all_secrets(
                        f"AI bridge suggestion unavailable ({exc}); used deterministic bridge job."
                    )

        created, rollup = self._db.insert_bridge_part(
            part_id,
            placement=norm_placement,
            job=final_job,
            example_text=final_example,
        )
        return {
            "part": created,
            "placement": norm_placement,
            "anchor_part_id": part_id,
            "source": source,
            "warning": warning,
            "paragraph_id": created["paragraph_id"],
            "paragraph_rollup": rollup,
        }


class OutlineParserService:
    """AI + deterministic Raw-Outline-to-Boxes parser with safe preview and atomic append/replace apply."""

    def __init__(self, db: Database, config: "ConfigStore", llm: LLMClient) -> None:
        self._db = db
        self._config = config
        self._llm = llm

    def _resolve_slot(self, preferred_slot: str | None = None) -> dict[str, str] | None:
        if preferred_slot:
            if preferred_slot not in ("fast", "frontier"):
                raise ValidationError("slot must be 'fast' or 'frontier'.")
            slot = self._config.get_slot_config(preferred_slot)
            return slot if slot.get("api_key") else None
        for name in ("fast", "frontier"):
            slot = self._config.get_slot_config(name)
            if slot.get("api_key"):
                return slot
        return None

    def _parse_with_ai(
        self,
        paper: dict[str, Any],
        raw_text: str,
        *,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        slot = self._resolve_slot(slot_name)
        if slot is None:
            fallback_slot = self._config.get_slot_config(slot_name or "fast")
            raise LLMConfigError(
                f"No API key configured for provider '{fallback_slot['provider']}'. Add an API key in Settings or use deterministic mode.",
                code="missing_api_key",
            )

        user_prompt = (
            f"TARGET PAPER TITLE: {paper['title']}\n"
            f"CURRENT PAPER THESIS: {paper['thesis'] or '(not stated)'}\n\n"
            f"RAW OUTLINE / NOTES TO PARSE INTO SECTIONS -> PARAGRAPHS -> ATOMIC 1-3 SENTENCE PARTS:\n"
            f"{raw_text}"
        )
        raw_json = self._llm.generate_json(
            provider=slot["provider"],
            model=slot["model"],
            api_key=slot["api_key"],
            base_url=slot["base_url"],
            system_prompt=OUTLINE_PARSE_SYSTEM_PROMPT,
            user_prompt=user_prompt,
        )
        try:
            return validate_strict_outline_tree(raw_json, fallback_title=paper["title"])
        except ValidationError as exc:
            raise LLMSchemaError(f"AI outline JSON failed strict schema validation: {exc}") from exc

    def parse_paper_outline(
        self,
        paper_id: int,
        *,
        raw_text: str | None = None,
        mode: str = "auto",
        apply: bool = False,
        strategy: str = "append",
        parsed_tree: dict[str, Any] | None = None,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        norm_mode = (mode or "auto").strip().lower()
        if norm_mode not in ("auto", "ai", "deterministic"):
            raise ValidationError(
                f"Invalid parse mode '{mode}'. Expected 'auto', 'ai', or 'deterministic'."
            )
        norm_strategy = (strategy or "append").strip().lower()
        if norm_strategy not in ("append", "replace"):
            raise ValidationError(
                f"Invalid apply strategy '{strategy}'. Expected 'append' or 'replace'."
            )

        paper = self._db.get_paper_tree(paper_id)
        parser_used = "deterministic"
        fallback_reason: str | None = None
        warning: str | None = None

        if parsed_tree is not None:
            tree = validate_strict_outline_tree(parsed_tree, fallback_title=paper["title"])
            parser_used = "parsed_tree"
        else:
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise ValidationError("Provide non-empty 'raw_text' (or 'content') or a 'parsed_tree'.")

            if norm_mode == "deterministic":
                tree = parse_raw_outline_deterministic(raw_text, fallback_title=paper["title"])
                parser_used = "deterministic"
            elif norm_mode == "ai":
                tree = self._parse_with_ai(paper, raw_text, slot_name=slot_name)
                parser_used = "ai"
            else:
                # mode == "auto": prefer AI when configured, gracefully fall back to deterministic.
                slot = self._resolve_slot(slot_name)
                if slot is None:
                    tree = parse_raw_outline_deterministic(raw_text, fallback_title=paper["title"])
                    parser_used = "deterministic"
                    fallback_reason = "no_api_key"
                    warning = "No LLM API key configured; parsed deterministically."
                else:
                    try:
                        tree = self._parse_with_ai(paper, raw_text, slot_name=slot_name)
                        parser_used = "ai"
                    except LLMError as exc:
                        tree = parse_raw_outline_deterministic(raw_text, fallback_title=paper["title"])
                        parser_used = "deterministic"
                        fallback_reason = exc.code
                        warning = self._config.redact_all_secrets(
                            f"AI outline parser unavailable ({exc}); fell back to deterministic parser."
                        )

        summary = summarize_outline_tree(tree)
        updated_paper: dict[str, Any] | None = None
        deleted_scoped_readings = 0
        if apply:
            updated_paper, deleted_scoped_readings = self._db.apply_parsed_outline(
                paper_id,
                tree,
                strategy=norm_strategy,
            )

        return {
            "paper_id": paper_id,
            "mode": norm_mode,
            "parser_used": parser_used,
            "fallback_reason": fallback_reason,
            "warning": warning,
            "applied": bool(apply),
            "strategy": norm_strategy,
            "parsed_tree": tree,
            "summary": summary,
            "paper": updated_paper,
            "deleted_scoped_readings": deleted_scoped_readings,
        }
