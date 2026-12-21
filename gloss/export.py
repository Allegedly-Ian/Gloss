"""Assembled manuscript exporters for clean & annotated Markdown (`.md`) and standalone compilable LaTeX (`.tex`)."""

from __future__ import annotations

import re
import secrets
from typing import Any

from .db import ValidationError
from .text_metrics import extract_direct_quotes

_ROMAN_1_TO_39_RE = r"(?:X{0,3}(?:IX|IV|V?I{1,3})|X{1,3}(?:IX|IV|V?I{0,3}))"
_LATEX_LEADING_SEC_NUM_RE = re.compile(
    r"^\s*(?:"
    r"(?i:(?:Section|Sec\.?)\s+)\d+(?:\.\d+)*(?:\s*[.:)]\s*|\s+[\-\u2013\u2014]\s+|\s+)"
    r"|\d+(?:\.\d+)*(?:\s*[.:)]\s+|\s+[\-\u2013\u2014]\s+)"
    rf"|(?i:(?:Section|Sec\.?)\s+{_ROMAN_1_TO_39_RE})(?:\s*[.:)]\s*|\s+[\-\u2013\u2014]\s+|\s+)"
    rf"|{_ROMAN_1_TO_39_RE}(?:\s*[.:)]\s+|\s+[\-\u2013\u2014]\s+)"
    r")"
)

_LATEX_CHAR_MAP: dict[str, str] = {
    "\\": r"\textbackslash{}",
    "{": r"\{",
    "}": r"\}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "`": r"\textasciigrave{}",
    "\u2212": r"\ensuremath{-}",
    "\u201c": "``",
    "\u201d": "''",
    "\u2018": "`",
    "\u2019": "'",
    "\u2014": "---",
    "\u2013": "--",
    "\u2026": r"\ldots{}",
}

_LATEX_SPECIAL_RE = re.compile(
    r'([\\{}&%$#_~^`\u2212\u201c\u201d\u2018\u2019\u2014\u2013\u2026"])'
)

_BARE_SINGLE_PAGE_RE = re.compile(r"^(printed\s+)?(\d+)$", re.IGNORECASE)
_BARE_PAGE_RANGE_RE = re.compile(
    r"^(printed\s+)?(\d+)\s*[-\u2013\u2014]\s*(\d+)$", re.IGNORECASE
)
_DUP_PAGE_RANGE_RE = re.compile(
    r"^(printed\s+)?pp?\.\s*(\d+)\s*[-\u2013\u2014]\s*(\d+)$", re.IGNORECASE
)
_PRINTED_PREFIX_RE = re.compile(r"^printed\s+", re.IGNORECASE)
_NORM_SOURCE_PUNCT_RE = re.compile(r"[()\[\],.:;]+")


def escape_latex(text: str) -> str:
    """Escape LaTeX special characters in a single pass and convert straight quotes to ``...''."""
    if not text:
        return ""
    open_double = True
    pieces: list[str] = []
    last = 0
    for m in _LATEX_SPECIAL_RE.finditer(text):
        pieces.append(text[last : m.start()])
        ch = m.group(1)
        if ch == '"':
            pieces.append("``" if open_double else "''")
            open_double = not open_double
        else:
            pieces.append(_LATEX_CHAR_MAP[ch])
        last = m.end()
    pieces.append(text[last:])
    return "".join(pieces)


def strip_leading_section_number(title: str) -> str:
    """Strip leading numeric prefixes like `'1. '` for LaTeX `\\section{...}` commands."""
    raw = (title or "").strip()
    stripped = _LATEX_LEADING_SEC_NUM_RE.sub("", raw).strip()
    return stripped or raw


def _validate_export_mode(mode: str) -> str:
    norm = (mode or "clean").strip().lower()
    if norm == "manuscript":
        return "clean"
    if norm not in ("clean", "annotated"):
        raise ValidationError(
            f"Unsupported export mode '{mode}'. Expected 'clean', 'manuscript', or 'annotated'."
        )
    return norm


def _format_locator(locator: str) -> str:
    clean = " ".join((locator or "").split()).strip()
    if not clean:
        return ""
    m_single = _BARE_SINGLE_PAGE_RE.fullmatch(clean)
    if m_single:
        prefix = m_single.group(1) or ""
        return f"{prefix}p. {m_single.group(2)}"
    m_bare_range = _BARE_PAGE_RANGE_RE.fullmatch(clean)
    if m_bare_range:
        prefix = m_bare_range.group(1) or ""
        start, end = m_bare_range.group(2), m_bare_range.group(3)
        if start == end:
            return f"{prefix}p. {start}"
        rest = clean[len(prefix) :].strip() if prefix else clean
        return f"{prefix}pp. {rest}"
    m_dup = _DUP_PAGE_RANGE_RE.fullmatch(clean)
    if m_dup and m_dup.group(2) == m_dup.group(3):
        prefix = m_dup.group(1) or ""
        return f"{prefix}p. {m_dup.group(2)}"
    return clean


def _normalize_dedup_key(source: str, locator: str) -> tuple[str, str]:
    src = " ".join((source or "").split()).strip().lower()
    src = src.replace("&", " and ")
    src = _NORM_SOURCE_PUNCT_RE.sub(" ", src)
    src = " ".join(src.split())

    raw_loc = " ".join((locator or "").split()).strip()
    raw_loc = _PRINTED_PREFIX_RE.sub("", raw_loc).strip()
    raw_loc = re.sub(r"(\d)\s*[-\u2013\u2014]\s*(\d)", r"\1-\2", raw_loc)
    raw_loc = re.sub(r"\bp\.(\d)", r"p. \1", raw_loc, flags=re.IGNORECASE)
    raw_loc = re.sub(r"\bpp\.(\d)", r"pp. \1", raw_loc, flags=re.IGNORECASE)
    loc = _format_locator(raw_loc).lower()
    loc = re.sub(r"^p\.\s*(\d+-\d+)$", r"pp. \1", loc)
    loc = " ".join(loc.split())
    return src, loc


class _FootnoteRegistry:
    """Collects and deduplicates PDF Library page-locator footnotes across citations, quotes, and readings."""

    def __init__(self, paper_tree: dict[str, Any]) -> None:
        self.entries: list[dict[str, Any]] = []
        self._key_to_num: dict[tuple[str, str], int] = {}
        self._emitted_tex_nums: set[int] = set()
        self._tex_token_prefix = f"\x00GLOSSFN_{secrets.token_hex(8)}_"
        self._doc_title_by_id: dict[str, str] = {}
        self.readings_by_scope: dict[tuple[str, int], list[dict[str, Any]]] = {}

        for r in paper_tree.get("readings") or []:
            scope_type = str(r.get("scope_type") or "")
            scope_id = int(r.get("scope_id") or 0)
            self.readings_by_scope.setdefault((scope_type, scope_id), []).append(r)
            did = str(r.get("doc_id") or "").strip()
            dtitle = str(r.get("doc_title") or "").strip()
            if did and dtitle:
                self._doc_title_by_id[did.lower()] = dtitle

    def _resolve_source_display(self, source: str, doc_id: str = "") -> str:
        clean_src = " ".join((source or "").split()).strip()
        clean_did = " ".join((doc_id or "").split()).strip()
        if clean_src and clean_src.lower() in self._doc_title_by_id:
            return self._doc_title_by_id[clean_src.lower()]
        if clean_src:
            return clean_src
        if clean_did and clean_did.lower() in self._doc_title_by_id:
            return self._doc_title_by_id[clean_did.lower()]
        return clean_did or "PDF Library"

    def register(
        self,
        *,
        source: str,
        locator: str,
        detail: str = "",
        doc_id: str = "",
    ) -> int | None:
        display_source = self._resolve_source_display(source, doc_id=doc_id)
        display_locator = _format_locator(locator)
        clean_detail = " ".join((detail or "").split()).strip()
        if not display_source and not display_locator:
            return None

        key = _normalize_dedup_key(display_source, display_locator)
        if key in self._key_to_num:
            num = self._key_to_num[key]
            # Upgrade detail if the existing entry had none and this one adds verification info.
            existing = self.entries[num - 1]
            if not existing["detail"] and clean_detail:
                existing["detail"] = clean_detail
                existing["text"] = self._format_text(
                    existing["source"], existing["locator"], existing["detail"]
                )
            return num

        num = len(self.entries) + 1
        text = self._format_text(display_source, display_locator, clean_detail)
        self.entries.append(
            {
                "num": num,
                "source": display_source,
                "locator": display_locator,
                "detail": clean_detail,
                "text": text,
            }
        )
        self._key_to_num[key] = num
        return num

    @staticmethod
    def _format_text(source: str, locator: str, detail: str) -> str:
        head = ", ".join(part for part in (source, locator) if part)
        if detail:
            return f"{head} ({detail})"
        return head

    def collect_for_part(self, part: dict[str, Any]) -> list[int]:
        nums: list[int] = []

        def _add(num: int | None) -> None:
            if num is not None and num not in nums:
                nums.append(num)

        # 1. Verified direct quotes (exact or near match currently quoted intact in draft_text)
        draft_text = str(part.get("draft_text") or "")
        present_quotes = (
            set(extract_direct_quotes(draft_text, min_length=1))
            if draft_text.strip()
            else set()
        )
        for qv in part.get("quote_verifications") or []:
            if not isinstance(qv, dict):
                continue
            match_type = str(qv.get("best_match") or qv.get("match_type") or "").strip().lower()
            if match_type not in ("exact", "near"):
                continue
            q_norm = " ".join(str(qv.get("quote") or "").split()).strip()
            if not q_norm or q_norm not in present_quotes:
                continue
            src = str(
                qv.get("matched_doc_title")
                or qv.get("doc_title")
                or qv.get("matched_doc_id")
                or qv.get("doc_id")
                or ""
            ).strip()
            did = str(qv.get("matched_doc_id") or qv.get("doc_id") or "").strip()
            page = str(qv.get("page") or qv.get("locator") or "").strip()
            label = "verified exact quote" if match_type == "exact" else "verified near-match quote"
            _add(self.register(source=src, locator=page, detail=label, doc_id=did))

        # 2. Frontier accuracy citations
        for cit in part.get("accuracy_citations") or []:
            if isinstance(cit, str) and cit.strip():
                _add(self.register(source="PDF Library", locator=cit.strip()))
            elif isinstance(cit, dict):
                src = str(
                    cit.get("source") or cit.get("doc_title") or cit.get("doc_id") or ""
                ).strip()
                loc = str(cit.get("locator") or cit.get("page") or "").strip()
                note = str(cit.get("note") or "").strip()
                if src or loc:
                    _add(self.register(source=src, locator=loc, detail=note))

        # 3. Part-scoped attached readings
        part_id = int(part.get("id") or 0)
        for r in self.readings_by_scope.get(("part", part_id), []):
            _add(self._register_reading(r))

        return nums

    def collect_for_scope(self, scope_type: str, scope_id: int) -> list[int]:
        nums: list[int] = []
        for r in self.readings_by_scope.get((scope_type, int(scope_id)), []):
            num = self._register_reading(r)
            if num is not None and num not in nums:
                nums.append(num)
        return nums

    def _register_reading(self, reading: dict[str, Any]) -> int | None:
        doc_id = str(reading.get("doc_id") or "").strip()
        doc_title = str(reading.get("doc_title") or "").strip()
        locator = str(reading.get("locator") or "").strip()
        kind = str(reading.get("kind") or "").strip()
        if not locator and kind:
            locator = kind
        return self.register(
            source=doc_title or doc_id,
            locator=locator,
            doc_id=doc_id,
        )

    def format_md_markers(self, nums: list[int]) -> str:
        if not nums:
            return ""
        return "".join(f"[^{n}]" for n in nums)

    def format_tex_footnotes(self, nums: list[int]) -> str:
        """Emit deduplicated placeholders resolved to escaped `\\footnote{...}` commands after full collection."""
        pieces: list[str] = []
        for n in nums:
            if n in self._emitted_tex_nums:
                continue
            self._emitted_tex_nums.add(n)
            pieces.append(f"{self._tex_token_prefix}{n}\x00")
        return "".join(pieces)

    def resolve_tex_footnotes(self, tex: str) -> str:
        """Substitute deferred footnote placeholders using each entry's final upgraded text."""
        if not self._emitted_tex_nums:
            return tex
        for n in self._emitted_tex_nums:
            entry = self.entries[n - 1]
            placeholder = f"{self._tex_token_prefix}{n}\x00"
            tex = tex.replace(placeholder, rf"\footnote{{{escape_latex(entry['text'])}}}")
        return tex


def _assemble_paragraph_text(
    paragraph: dict[str, Any],
    *,
    include_placeholders: bool,
    footnotes: _FootnoteRegistry | None = None,
    extra_scopes: list[tuple[str, int]] | None = None,
    fmt: str = "markdown",
) -> str:
    segments: list[str] = []
    para_seen_nums: set[int] = set()

    for pt in paragraph.get("parts", []):
        draft = " ".join(str(pt.get("draft_text") or "").split()).strip()
        piece = ""
        if draft:
            piece = escape_latex(draft) if fmt == "latex" else draft
        elif include_placeholders:
            job = " ".join(str(pt.get("job") or "Unwritten part").split()).strip()
            todo = f"[TODO: {job}]"
            piece = escape_latex(todo) if fmt == "latex" else todo

        if piece:
            if footnotes is not None:
                pt_nums = [n for n in footnotes.collect_for_part(pt) if n not in para_seen_nums]
                para_seen_nums.update(pt_nums)
                if pt_nums:
                    piece += (
                        footnotes.format_tex_footnotes(pt_nums)
                        if fmt == "latex"
                        else footnotes.format_md_markers(pt_nums)
                    )
            segments.append(piece)

    joined = " ".join(segments).strip()
    if joined and footnotes is not None and extra_scopes:
        extra_nums: list[int] = []
        for scope_type, scope_id in extra_scopes:
            for n in footnotes.collect_for_scope(scope_type, scope_id):
                if n not in para_seen_nums and n not in extra_nums:
                    extra_nums.append(n)
        para_seen_nums.update(extra_nums)
        if extra_nums:
            joined += (
                footnotes.format_tex_footnotes(extra_nums)
                if fmt == "latex"
                else footnotes.format_md_markers(extra_nums)
            )
    return joined


def render_paper_markdown(
    paper_tree: dict[str, Any],
    *,
    include_placeholders: bool = False,
    mode: str = "clean",
    include_footnotes: bool = False,
) -> str:
    """Render assembled manuscript prose as clean or annotated Markdown (`.md`) with optional footnotes."""
    norm_mode = _validate_export_mode(mode)
    footnotes = _FootnoteRegistry(paper_tree) if include_footnotes else None

    title = " ".join(str(paper_tree.get("title") or "").split()).strip() or "Untitled Paper"
    author = " ".join(str(paper_tree.get("author") or "").split()).strip()
    thesis = " ".join(str(paper_tree.get("thesis") or "").split()).strip()
    paper_id = int(paper_tree.get("id") or 0)

    lines: list[str] = [f"# {title}"]
    if author:
        lines.append("")
        lines.append(f"*{author}*")

    if norm_mode == "annotated":
        referenced_md_nums: set[int] = set()

        def _emit_md_markers(nums: list[int]) -> str:
            if footnotes is None or not nums:
                return ""
            referenced_md_nums.update(nums)
            return footnotes.format_md_markers(nums)

        if thesis:
            lines.append("")
            lines.append(f"> **Thesis:** {thesis}")

        for s_idx, sec in enumerate(paper_tree.get("sections", []), start=1):
            sec_title = (
                " ".join(str(sec.get("title") or "").split()).strip() or f"Section {s_idx}"
            )
            sec_job = " ".join(str(sec.get("job") or "").split()).strip()
            sec_id = int(sec.get("id") or 0)
            sec_nums = (
                footnotes.collect_for_scope("section", sec_id)
                if footnotes is not None
                else []
            )
            lines.append("")
            lines.append(f"## {sec_title}")
            if sec_job:
                sec_suffix = _emit_md_markers(sec_nums)
                lines.append("")
                lines.append(f"> **Section Job:** {sec_job}{sec_suffix}")
                sec_nums = []

            for p_idx, para in enumerate(sec.get("paragraphs", []), start=1):
                para_job = " ".join(str(para.get("job") or "").split()).strip()
                para_id = int(para.get("id") or 0)
                para_nums = (
                    footnotes.collect_for_scope("paragraph", para_id)
                    if footnotes is not None
                    else []
                )
                combined_para_nums = list(dict.fromkeys(sec_nums + para_nums))
                sec_nums = []

                lines.append("")
                lines.append(f"### Paragraph {s_idx}.{p_idx}")
                if para_job:
                    p_suffix = _emit_md_markers(combined_para_nums)
                    lines.append(f"> **Paragraph Job:** {para_job}{p_suffix}")
                    combined_para_nums = []

                for pt_idx, pt in enumerate(para.get("parts", []), start=1):
                    pt_job = " ".join(str(pt.get("job") or "").split()).strip()
                    draft = " ".join(str(pt.get("draft_text") or "").split()).strip()
                    status = str(pt.get("accuracy_status") or "ungraded").strip()
                    sent_cnt = int(pt.get("sentence_count") or 0)
                    pt_nums = (
                        list(dict.fromkeys(footnotes.collect_for_part(pt) + combined_para_nums))
                        if footnotes is not None
                        else []
                    )
                    combined_para_nums = []
                    markers = _emit_md_markers(pt_nums)

                    lines.append("")
                    lines.append(f"#### Part {s_idx}.{p_idx}.{pt_idx} [{status}, {sent_cnt} sent.]")
                    if pt_job:
                        lines.append(f"- **Part Job:** {pt_job}")
                    if draft:
                        lines.append("")
                        lines.append(f"{draft}{markers}")
                    elif include_placeholders:
                        todo_job = pt_job or "Unwritten part"
                        lines.append("")
                        lines.append(f"[TODO: {todo_job}]{markers}")
                    else:
                        lines.append("")
                        lines.append(f"*(Unwritten)*{markers}")

                    acc_summary = " ".join(str(pt.get("accuracy_summary") or "").split()).strip()
                    if status != "ungraded" and acc_summary:
                        lines.append("")
                        lines.append(f"- **Accuracy ({status.upper()}):** {acc_summary}")

                if footnotes is not None and combined_para_nums:
                    lines.append(
                        f"> **Scoped Readings:** {_emit_md_markers(combined_para_nums)}"
                    )
                    combined_para_nums = []

            if footnotes is not None and sec_nums:
                lines.append("")
                lines.append(f"> **Section Readings:** {_emit_md_markers(sec_nums)}")
                sec_nums = []

        if footnotes is not None:
            paper_nums = footnotes.collect_for_scope("paper", paper_id)
            if paper_nums:
                unreferenced = [n for n in paper_nums if n not in referenced_md_nums]
                if unreferenced:
                    lines.append("")
                    lines.append(
                        f"**Paper Readings:** {_emit_md_markers(unreferenced)}"
                    )
    else:
        # Clean manuscript mode (byte-for-byte backward compatible when include_footnotes=False)
        attached_paper_scope = False

        for sec in paper_tree.get("sections", []):
            sec_title = (
                " ".join(str(sec.get("title") or "").split()).strip() or "Untitled Section"
            )
            sec_id = int(sec.get("id") or 0)
            attached_sec_scope = False
            para_blocks: list[str] = []
            for para in sec.get("paragraphs", []):
                para_id = int(para.get("id") or 0)
                extra_scopes: list[tuple[str, int]] = []
                if footnotes is not None:
                    extra_scopes.append(("paragraph", para_id))
                    if not attached_sec_scope:
                        extra_scopes.append(("section", sec_id))
                    if not attached_paper_scope:
                        extra_scopes.append(("paper", paper_id))
                assembled = _assemble_paragraph_text(
                    para,
                    include_placeholders=include_placeholders,
                    footnotes=footnotes,
                    extra_scopes=extra_scopes if footnotes is not None else None,
                    fmt="markdown",
                )
                if assembled:
                    attached_sec_scope = True
                    attached_paper_scope = True
                    para_blocks.append(assembled)

            if para_blocks or include_placeholders:
                lines.append("")
                lines.append(f"## {sec_title}")
                for blk in para_blocks:
                    lines.append("")
                    lines.append(blk)
                if footnotes is not None and not attached_sec_scope:
                    sec_nums = footnotes.collect_for_scope("section", sec_id)
                    if sec_nums:
                        lines.append("")
                        lines.append(f"References{footnotes.format_md_markers(sec_nums)}")

        if footnotes is not None and not attached_paper_scope:
            paper_nums = footnotes.collect_for_scope("paper", paper_id)
            if paper_nums:
                lines.append("")
                lines.append(f"References{footnotes.format_md_markers(paper_nums)}")

    if footnotes is not None and footnotes.entries:
        lines.append("")
        lines.append("---")
        lines.append("")
        for entry in footnotes.entries:
            lines.append(f"[^{entry['num']}]: {entry['text']}")

    return "\n".join(lines).rstrip() + "\n"


def render_paper_latex(
    paper_tree: dict[str, Any],
    *,
    include_placeholders: bool = False,
    mode: str = "clean",
    include_footnotes: bool = False,
) -> str:
    """Render assembled manuscript prose as a standalone compilable LaTeX `.tex` document."""
    norm_mode = _validate_export_mode(mode)
    footnotes = _FootnoteRegistry(paper_tree) if include_footnotes else None

    title = escape_latex(
        " ".join(str(paper_tree.get("title") or "").split()).strip() or "Untitled Paper"
    )
    author = escape_latex(" ".join(str(paper_tree.get("author") or "").split()).strip())
    raw_thesis = " ".join(str(paper_tree.get("thesis") or "").split()).strip()
    paper_id = int(paper_tree.get("id") or 0)

    lines: list[str] = [
        r"\documentclass[12pt]{article}",
        r"\usepackage[utf8]{inputenc}",
        r"\usepackage[T1]{fontenc}",
        r"\usepackage{lmodern}",
        r"\usepackage[margin=1in]{geometry}",
        r"\usepackage{setspace}",
        r"\onehalfspacing",
        "",
        rf"\title{{{title}}}",
        rf"\author{{{author}}}",
        r"\date{}",
        "",
        r"\begin{document}",
        r"\maketitle",
    ]

    if norm_mode == "annotated":
        if raw_thesis:
            lines.append("")
            lines.append(r"\begin{quote}")
            lines.append(rf"\textbf{{Thesis:}} {escape_latex(raw_thesis)}")
            lines.append(r"\end{quote}")

        for s_idx, sec in enumerate(paper_tree.get("sections", []), start=1):
            raw_sec_title = (
                " ".join(str(sec.get("title") or "").split()).strip() or f"Section {s_idx}"
            )
            clean_sec_title = escape_latex(strip_leading_section_number(raw_sec_title))
            sec_job = " ".join(str(sec.get("job") or "").split()).strip()
            sec_id = int(sec.get("id") or 0)
            sec_nums = (
                footnotes.collect_for_scope("section", sec_id)
                if footnotes is not None
                else []
            )
            lines.append("")
            lines.append(rf"\section{{{clean_sec_title}}}")
            if sec_job:
                sec_fn = footnotes.format_tex_footnotes(sec_nums) if (footnotes and sec_nums) else ""
                sec_nums = []
                lines.append(r"\begin{quote}")
                lines.append(rf"\textbf{{Section Job:}} {escape_latex(sec_job)}{sec_fn}")
                lines.append(r"\end{quote}")

            for p_idx, para in enumerate(sec.get("paragraphs", []), start=1):
                para_job = " ".join(str(para.get("job") or "").split()).strip()
                para_id = int(para.get("id") or 0)
                para_nums = (
                    footnotes.collect_for_scope("paragraph", para_id)
                    if footnotes is not None
                    else []
                )
                combined_para_nums = list(dict.fromkeys(sec_nums + para_nums))
                sec_nums = []

                lines.append("")
                lines.append(rf"\subsection*{{Paragraph {s_idx}.{p_idx}}}")
                if para_job:
                    para_fn = (
                        footnotes.format_tex_footnotes(combined_para_nums)
                        if (footnotes and combined_para_nums)
                        else ""
                    )
                    combined_para_nums = []
                    lines.append(
                        rf"\noindent\textbf{{Paragraph Job:}} \textit{{{escape_latex(para_job)}}}{para_fn}\par"
                    )

                for pt_idx, pt in enumerate(para.get("parts", []), start=1):
                    pt_job = " ".join(str(pt.get("job") or "").split()).strip()
                    draft = " ".join(str(pt.get("draft_text") or "").split()).strip()
                    status = str(pt.get("accuracy_status") or "ungraded").strip()
                    sent_cnt = int(pt.get("sentence_count") or 0)
                    pt_nums = (
                        list(dict.fromkeys(footnotes.collect_for_part(pt) + combined_para_nums))
                        if footnotes is not None
                        else []
                    )
                    combined_para_nums = []
                    tex_fn = footnotes.format_tex_footnotes(pt_nums) if (footnotes and pt_nums) else ""

                    pt_heading = escape_latex(f"Part {s_idx}.{p_idx}.{pt_idx} ({status}, {sent_cnt} sent.)")
                    lines.append("")
                    lines.append(rf"\paragraph{{{pt_heading}}}")
                    if pt_job:
                        lines.append(rf"\noindent\textbf{{Part Job:}} \textit{{{escape_latex(pt_job)}}}\par")
                    if draft:
                        lines.append(f"{escape_latex(draft)}{tex_fn}")
                    elif include_placeholders:
                        todo = f"[TODO: {pt_job or 'Unwritten part'}]"
                        lines.append(f"{escape_latex(todo)}{tex_fn}")
                    else:
                        lines.append(rf"\textit{{(Unwritten)}}{tex_fn}")

                    acc_summary = " ".join(str(pt.get("accuracy_summary") or "").split()).strip()
                    if status != "ungraded" and acc_summary:
                        lines.append(
                            rf"\noindent\textit{{Accuracy ({escape_latex(status.upper())}): {escape_latex(acc_summary)}}}\par"
                        )

                if footnotes is not None and combined_para_nums:
                    rem_para_fn = footnotes.format_tex_footnotes(combined_para_nums)
                    combined_para_nums = []
                    if rem_para_fn:
                        lines.append(rf"\noindent\textbf{{Scoped Readings}}{rem_para_fn}\par")

            if footnotes is not None and sec_nums:
                rem_sec_fn = footnotes.format_tex_footnotes(sec_nums)
                sec_nums = []
                if rem_sec_fn:
                    lines.append(rf"\noindent\textbf{{Section Readings}}{rem_sec_fn}\par")

        if footnotes is not None:
            paper_nums = footnotes.collect_for_scope("paper", paper_id)
            tail_fn = footnotes.format_tex_footnotes(paper_nums)
            if tail_fn:
                lines.append("")
                lines.append(rf"\noindent\textbf{{Primary Readings}}{tail_fn}\par")
    else:
        # Clean LaTeX manuscript mode (byte-for-byte backward compatible when include_footnotes=False)
        attached_paper_scope = False

        for sec in paper_tree.get("sections", []):
            raw_sec_title = (
                " ".join(str(sec.get("title") or "").split()).strip() or "Untitled Section"
            )
            clean_sec_title = escape_latex(strip_leading_section_number(raw_sec_title))
            sec_id = int(sec.get("id") or 0)
            attached_sec_scope = False
            para_blocks: list[str] = []
            for para in sec.get("paragraphs", []):
                para_id = int(para.get("id") or 0)
                extra_scopes: list[tuple[str, int]] = []
                if footnotes is not None:
                    extra_scopes.append(("paragraph", para_id))
                    if not attached_sec_scope:
                        extra_scopes.append(("section", sec_id))
                    if not attached_paper_scope:
                        extra_scopes.append(("paper", paper_id))
                assembled = _assemble_paragraph_text(
                    para,
                    include_placeholders=include_placeholders,
                    footnotes=footnotes,
                    extra_scopes=extra_scopes if footnotes is not None else None,
                    fmt="latex",
                )
                if assembled:
                    attached_sec_scope = True
                    attached_paper_scope = True
                    para_blocks.append(assembled)

            if para_blocks or include_placeholders:
                lines.append("")
                lines.append(rf"\section{{{clean_sec_title}}}")
                for blk in para_blocks:
                    lines.append("")
                    lines.append(blk)
                if footnotes is not None and not attached_sec_scope:
                    sec_nums = footnotes.collect_for_scope("section", sec_id)
                    sec_fn = footnotes.format_tex_footnotes(sec_nums)
                    if sec_fn:
                        lines.append("")
                        lines.append(rf"\noindent References{sec_fn}")

        if footnotes is not None and not attached_paper_scope:
            paper_nums = footnotes.collect_for_scope("paper", paper_id)
            tail_fn = footnotes.format_tex_footnotes(paper_nums)
            if tail_fn:
                lines.append("")
                lines.append(rf"\noindent References{tail_fn}")

    lines.append("")
    lines.append(r"\end{document}")
    out = "\n".join(lines) + "\n"
    if footnotes is not None:
        out = footnotes.resolve_tex_footnotes(out)
    return out


def slugify_filename(title: str, fallback: str = "paper") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return slug[:64] or fallback
