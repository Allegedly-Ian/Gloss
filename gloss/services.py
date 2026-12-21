"""Application domain services: real-time Part coaching, example generation, readings, and frontier accuracy grading."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Iterator

from .db import Database, NotFoundError, ValidationError, utc_now_iso
from .library_mcp import LibraryError, LibraryMCPClient, interpret_verify_quote_result
from .llm import (
    LLMClient,
    LLMConfigError,
    LLMError,
    LLMSchemaError,
    extract_json_object,
    extract_partial_coach_fields,
    validate_accuracy_payload,
    validate_coach_payload,
    validate_example_payload,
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
            paragraph_rollup = self._db.get_paragraph_rollup(part["paragraph_id"])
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
            },
        )

        fallback_reason: str | None = None

        def _on_fallback(reason: str) -> None:
            nonlocal fallback_reason
            fallback_reason = reason

        chunks: list[str] = []
        total_chars = 0
        raw_stream: Iterator[str] | None = None

        try:
            raw_stream = self._llm.iter_stream_text(
                provider=slot["provider"],
                model=slot["model"],
                api_key=slot["api_key"],
                base_url=slot["base_url"],
                system_prompt=COACH_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                on_fallback=_on_fallback,
            )
            for chunk in raw_stream:
                if self._db.is_coach_seq_stale(
                    part_id,
                    effective_seq,
                    had_nonempty_draft=had_nonempty_draft,
                ):
                    latest_part = self._db.get_part(part_id)
                    paragraph_rollup = self._db.get_paragraph_rollup(latest_part["paragraph_id"])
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
                    return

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
        except LLMError as exc:
            yield (
                "error",
                {
                    "part_id": part_id,
                    "seq": effective_seq,
                    "error": str(exc),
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
                    "error": str(exc),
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
                    "error": str(exc),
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

    def __init__(self, db: Database, library: LibraryMCPClient) -> None:
        self._db = db
        self._library = library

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

        rank = {"exact": 3, "near": 2, "not_found": 1, "error": 0}
        aggregated: list[dict[str, Any]] = []

        for quote in quotes:
            per_doc: list[dict[str, Any]] = []
            best_entry: dict[str, Any] | None = None

            for doc_id, doc_title in seen_docs.items():
                try:
                    out = self._library.verify_quote(doc_id=doc_id, quote=quote)
                    interpreted = interpret_verify_quote_result(
                        quote=quote,
                        doc_id=doc_id,
                        doc_title=doc_title,
                        tool_output=out,
                    )
                except LibraryError as exc:
                    interpreted = {
                        "quote": quote,
                        "doc_id": doc_id,
                        "doc_title": doc_title,
                        "match_type": "error",
                        "page": "",
                        "detail": f"Quote verification unavailable: {exc}",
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
                errors.append({"part_id": pid, "error": str(exc)})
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
                    warning = f"AI bridge suggestion unavailable ({exc}); used deterministic bridge job."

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
                        warning = f"AI outline parser unavailable ({exc}); fell back to deterministic parser."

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
