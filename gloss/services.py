"""Application domain services: real-time Part coaching, example generation, readings, and frontier accuracy grading."""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any, Iterator

from .db import Database, NotFoundError, ValidationError, utc_now_iso
from .library_mcp import (
    LibraryAuthError,
    LibraryConfigError,
    LibraryError,
    LibraryMCPClient,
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
Stay strictly within THIS Part's assigned job—do not pre-empt later sibling Parts in the same paragraph.
Write clear, publication-grade analytic philosophy prose (1 to 3 sentences total).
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


def _format_sibling_parts_block(sibling_parts: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for idx, sib in enumerate(sibling_parts, start=1):
        marker = ">>> THIS TARGET PART <<<" if sib.get("is_target") else "[SIBLING PART - DO NOT ENCROACH]"
        job_txt = sib.get("job") or "(no job stated)"
        lines.append(f"  Part {idx} {marker}: {job_txt}")
    return "\n".join(lines)


class CoachService:
    """Real-time fast-model coaching with monotonic sequence stale-response protection."""

    def __init__(self, db: Database, config: "ConfigStore", llm: LLMClient) -> None:
        self._db = db
        self._config = config
        self._llm = llm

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

        slot = self._config.get_slot_config("fast")
        part = ctx["part"]
        had_nonempty_draft = bool((part["draft_text"] or "").strip())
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
            draft_text=part["draft_text"],
            sentence_count=part["sentence_count"],
        )

        became_stale, updated_part = self._db.save_coach_result(
            part_id,
            effective_seq,
            feedback,
            had_nonempty_draft=had_nonempty_draft,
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
        had_nonempty_draft = bool((part["draft_text"] or "").strip())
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

        def _is_superseded() -> bool:
            return self._db.is_coach_seq_stale(
                part_id,
                effective_seq,
                had_nonempty_draft=had_nonempty_draft,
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
            for chunk in raw_stream:
                if _is_superseded():
                    raise LLMStreamCancelled("Superseded mid-stream by a newer coach request.")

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

            raw_json = extract_json_object("".join(chunks))
            feedback = validate_coach_payload(
                raw_json,
                draft_text=part["draft_text"],
                sentence_count=part["sentence_count"],
            )
            became_stale, updated_part = self._db.save_coach_result(
                part_id,
                effective_seq,
                feedback,
                had_nonempty_draft=had_nonempty_draft,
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
    ) -> dict[str, Any]:
        ctx = self._db.get_part_context(part_id)
        slot = self._resolve_generation_slot(slot_name)

        paper = ctx["paper"]
        section = ctx["section"]
        paragraph = ctx["paragraph"]
        part = ctx["part"]
        siblings_block = _format_sibling_parts_block(ctx["sibling_parts"])

        user_prompt = (
            f"PAPER TITLE: {paper['title']}\n"
            f"PAPER THESIS: {paper['thesis'] or '(not stated)'}\n\n"
            f"SECTION: {section['title']}\n"
            f"SECTION JOB: {section['job'] or '(not stated)'}\n\n"
            f"PARAGRAPH JOB: {paragraph['job'] or '(not stated)'}\n"
            f"ALL PARTS IN THIS PARAGRAPH:\n{siblings_block}\n\n"
            f"TARGET PART JOB: {part['job'] or '(write 1-3 sentences advancing the paragraph job)'}\n"
            "Write a concrete 1-to-3 sentence example illustrating how this Part could fulfill its job."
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
        return self._generate_batch(part_ids, only_missing=only_missing, slot_name=slot_name)

    def generate_paper_examples(
        self,
        paper_id: int,
        *,
        only_missing: bool = True,
        slot_name: str | None = None,
    ) -> dict[str, Any]:
        part_ids = self._db.list_part_ids_for_paper(paper_id)
        return self._generate_batch(part_ids, only_missing=only_missing, slot_name=slot_name)

    def _generate_batch(
        self,
        part_ids: list[int],
        *,
        only_missing: bool,
        slot_name: str | None,
    ) -> dict[str, Any]:
        updated_parts: list[dict[str, Any]] = []
        skipped = 0
        for pid in part_ids:
            current = self._db.get_part(pid)
            if only_missing and current["example_text"].strip():
                skipped += 1
                continue
            updated_parts.append(self.generate_part_example(pid, slot_name=slot_name))
        return {
            "generated_count": len(updated_parts),
            "skipped_count": skipped,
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

        scope_type = str(payload.get("scope_type") or "paper").strip().lower()
        raw_scope_id = payload.get("scope_id", paper_id if scope_type == "paper" else None)
        if raw_scope_id is None:
            raise ValidationError("scope_id is required.")
        scope_id = int(raw_scope_id)

        kind = str(payload.get("kind") or "pages").strip().lower()
        doc_id = str(payload.get("doc_id") or "").strip()
        doc_title = str(payload.get("doc_title") or doc_id).strip()
        locator = str(payload.get("locator") or "").strip()
        query_params = payload.get("query_params") if isinstance(payload.get("query_params"), dict) else {}

        pull = payload.get("pull")
        has_inline_content = isinstance(payload.get("content_text"), str) and bool(
            payload["content_text"].strip()
        )
        should_pull = bool(pull) or not has_inline_content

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
            content_text = str(payload.get("content_text") or "")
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
            start_page = int(merged["start_page"])
            end_page = int(merged["end_page"]) if merged.get("end_page") is not None else None
            raw_flag = bool(merged.get("raw", False))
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
            terms = str(merged.get("terms") or "").strip()
            if not terms:
                raise ValidationError("terms is required for concordance extracts.")
            context = int(merged.get("context", 1))
            limit = int(merged.get("limit", 40))
            offset = int(merged.get("offset", 0))
            pages = str(merged.get("pages") or "")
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
            query = str(merged.get("query") or "").strip()
            if not query:
                raise ValidationError("query is required for search extracts.")
            folder = str(merged.get("folder") or "")
            limit = int(merged.get("limit", 20))
            offset = int(merged.get("offset", 0))
            by_work = bool(merged.get("by_work", False))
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
        except LibraryError as exc:
            if clean_doc_id or attached_docs:
                warnings.append(
                    {
                        "stage": "search",
                        "doc_id": clean_doc_id or "",
                        "error": self._redact(str(exc)),
                    }
                )
            else:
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

        # 3. Combine, deduplicate, annotate `already_attached`, and shape attachable payloads
        combined_raw = concordance_hits + search_hits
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

_TOKEN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")
_CAP_BIGRAM_RE = re.compile(r"\b([A-Z][a-z]{2,}(?:'s)?\s+[A-Z][a-z]{2,})\b")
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
_CONC_LINE_RE = re.compile(
    r"^\s*(?:\[([^\]]+)\]|(?:\(([^)]+)\))|(?:pp?\.\s*\d+(?:\s*[-\u2013]\s*\d+)?))\s*[:\-–—]?\s*(.+)$",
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

    # Prefer capitalized philosophical bigrams appearing in Part/Paragraph/Section context.
    bigram_scores: dict[str, float] = {}
    bigram_canon: dict[str, str] = {}
    for text, weight in weighted_sources[:4]:
        if not text:
            continue
        for m in _CAP_BIGRAM_RE.finditer(text):
            phrase = " ".join(m.group(1).split())
            words = [_clean_term_token(w).lower() for w in phrase.split()]
            if any(w in _SCHOLARLY_STOPWORDS or len(w) < 3 for w in words):
                continue
            key = " ".join(words)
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
        # Distinguish plausible doc_id tokens (slugs with '-'/'_', known docs, or numeric IDs)
        if cand_doc.lower() in ("note", "error", "warning", "search", "query", "scope"):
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
        if stripped.lower().startswith("concordance in "):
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


def _reading_covers_page(reading: dict[str, Any], page_str: str) -> bool:
    if not page_str:
        return False
    target = page_str.strip().lower()
    loc = str(reading.get("locator") or "").lower()
    content = str(reading.get("content_text") or "").lower()
    if re.search(rf"\b{re.escape(target)}\b", loc):
        return True
    if target.isdigit():
        target_num = int(target)
        for m in re.finditer(r"\b(\d+)\s*[-\u2013]\s*(\d+)\b", loc):
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo <= target_num <= hi:
                return True
    if re.search(rf"(?:printed\s+|page\s+|\[p\.\s*){re.escape(target)}\b", content):
        return True
    return False


def _find_attached_scopes(
    cascaded_readings: list[dict[str, Any]],
    suggestion: dict[str, Any],
) -> list[str]:
    doc_id = str(suggestion.get("doc_id") or "").strip().lower()
    locator = " ".join(str(suggestion.get("locator") or "").lower().split())
    page = str(suggestion.get("page") or "").strip()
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
        elif page and _reading_covers_page(r, page):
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

    def evaluate_part(
        self,
        part_id: int,
        *,
        force: bool = True,
        trigger_source: str = "manual",
    ) -> dict[str, Any]:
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
        - Never mutates `accuracy_status` or `last_graded_hash`.
        """
        ctx = self._db.get_part_context(part_id)
        part = ctx["part"]
        draft_snapshot = part["draft_text"] or ""
        readings = ctx["readings"]
        quotes = extract_direct_quotes(draft_snapshot, min_length=20)

        seen_docs: dict[str, str] = {}
        clean_doc_id = (doc_id or "").strip()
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
            if any(v.get("best_match") == "error" for v in verifications):
                warning = "One or more PDF Library quote verification calls failed."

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
        rank = {"exact": 3, "near": 2, "not_found": 1, "error": 0, "unverified": 0}
        aggregated: list[dict[str, Any]] = []

        for quote in quotes:
            per_doc: list[dict[str, Any]] = []
            best_entry: dict[str, Any] | None = None

            for doc_id, doc_title in seen_docs.items():
                doc_page = page_hint if (page_hint is not None and doc_id == page_hint_doc_id) else None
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
                    interpreted = {
                        "quote": quote,
                        "doc_id": doc_id,
                        "doc_title": doc_title,
                        "match_type": "error",
                        "page": "",
                        "detail": self._config.redact_all_secrets(
                            f"Quote verification unavailable: {exc}"
                        ),
                    }
                per_doc.append(interpreted)
                if best_entry is None or rank.get(interpreted["match_type"], 0) > rank.get(
                    best_entry["match_type"], 0
                ):
                    best_entry = interpreted

            assert best_entry is not None
            aggregated.append(
                {
                    "quote": quote,
                    "best_match": best_entry["match_type"],
                    "matched_doc_id": best_entry["doc_id"],
                    "matched_doc_title": best_entry["doc_title"],
                    "page": best_entry["page"],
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

    def sweep_paper(
        self,
        paper_id: int,
        *,
        force: bool = False,
        trigger_source: str = "manual_sweep",
    ) -> dict[str, Any]:
        with self._sweep_lock:
            return self._sweep_paper_unlocked(
                paper_id,
                force=force,
                trigger_source=trigger_source,
            )

    def sweep_all_papers(
        self,
        *,
        force: bool = False,
        trigger_source: str = "scheduler",
    ) -> dict[str, Any]:
        with self._sweep_lock:
            papers = self._db.list_papers()
            evaluated = 0
            skipped_unchanged = 0
            skipped_empty = 0
            errors: list[dict[str, Any]] = []
            counts = {"green": 0, "yellow": 0, "red": 0}

            for p in papers:
                summary = self._sweep_paper_unlocked(
                    p["id"],
                    force=force,
                    trigger_source=trigger_source,
                    raise_on_part_error=False,
                )
                evaluated += summary["evaluated_count"]
                skipped_unchanged += summary["skipped_unchanged_count"]
                skipped_empty += summary["skipped_empty_count"]
                for st in ("green", "yellow", "red"):
                    counts[st] += summary["status_counts"][st]
                errors.extend(summary["errors"])

            return {
                "paper_count": len(papers),
                "evaluated_count": evaluated,
                "skipped_unchanged_count": skipped_unchanged,
                "skipped_empty_count": skipped_empty,
                "status_counts": counts,
                "errors": errors,
                "completed_at": utc_now_iso(),
            }

    def _sweep_paper_unlocked(
        self,
        paper_id: int,
        *,
        force: bool,
        trigger_source: str,
        raise_on_part_error: bool = True,
    ) -> dict[str, Any]:
        part_ids = self._db.list_part_ids_for_paper(paper_id)
        evaluated_parts: list[dict[str, Any]] = []
        skipped_unchanged = 0
        skipped_empty = 0
        counts = {"green": 0, "yellow": 0, "red": 0}
        errors: list[dict[str, Any]] = []

        for pid in part_ids:
            try:
                res = self.evaluate_part(pid, force=force, trigger_source=trigger_source)
            except Exception as exc:
                if raise_on_part_error:
                    raise
                errors.append(
                    {
                        "part_id": pid,
                        "error": self._config.redact_all_secrets(str(exc)),
                    }
                )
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
            "completed_at": utc_now_iso(),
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
