"""Assembled manuscript exporters for Markdown (`.md`) and standalone compilable LaTeX (`.tex`)."""

from __future__ import annotations

import re
from typing import Any

_LATEX_LEADING_SEC_NUM_RE = re.compile(
    r"^\s*(?:Section\s+)?\d+(?:\.\d+)*\s*[.:)\-\u2013\u2014]\s*",
    re.IGNORECASE,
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
    "\u201c": "``",
    "\u201d": "''",
    "\u2018": "`",
    "\u2019": "'",
    "\u2014": "---",
    "\u2013": "--",
    "\u2026": r"\ldots{}",
}

_LATEX_SPECIAL_RE = re.compile(
    r'([\\{}&%$#_~^\u201c\u201d\u2018\u2019\u2014\u2013\u2026"])'
)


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


def _assemble_paragraph_text(
    paragraph: dict[str, Any],
    *,
    include_placeholders: bool,
) -> str:
    segments: list[str] = []
    for pt in paragraph.get("parts", []):
        draft = " ".join(str(pt.get("draft_text") or "").split()).strip()
        if draft:
            segments.append(draft)
        elif include_placeholders:
            job = " ".join(str(pt.get("job") or "Unwritten part").split()).strip()
            segments.append(f"[TODO: {job}]")
    return " ".join(segments).strip()


def render_paper_markdown(
    paper_tree: dict[str, Any],
    *,
    include_placeholders: bool = False,
) -> str:
    """Render assembled manuscript prose as clean Markdown (`.md`)."""
    title = str(paper_tree.get("title") or "Untitled Paper").strip()
    author = str(paper_tree.get("author") or "").strip()
    lines: list[str] = [f"# {title}"]
    if author:
        lines.append("")
        lines.append(f"*{author}*")

    for sec in paper_tree.get("sections", []):
        sec_title = str(sec.get("title") or "Untitled Section").strip()
        para_blocks: list[str] = []
        for para in sec.get("paragraphs", []):
            assembled = _assemble_paragraph_text(para, include_placeholders=include_placeholders)
            if assembled:
                para_blocks.append(assembled)

        if para_blocks or include_placeholders:
            lines.append("")
            lines.append(f"## {sec_title}")
            for blk in para_blocks:
                lines.append("")
                lines.append(blk)

    return "\n".join(lines).rstrip() + "\n"


def render_paper_latex(
    paper_tree: dict[str, Any],
    *,
    include_placeholders: bool = False,
) -> str:
    """Render assembled manuscript prose as a standalone compilable LaTeX `.tex` document."""
    title = escape_latex(str(paper_tree.get("title") or "Untitled Paper").strip())
    author = escape_latex(str(paper_tree.get("author") or "").strip())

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

    for sec in paper_tree.get("sections", []):
        raw_sec_title = str(sec.get("title") or "Untitled Section").strip()
        clean_sec_title = escape_latex(strip_leading_section_number(raw_sec_title))
        para_blocks: list[str] = []
        for para in sec.get("paragraphs", []):
            assembled = _assemble_paragraph_text(para, include_placeholders=include_placeholders)
            if assembled:
                para_blocks.append(escape_latex(assembled))

        if para_blocks or include_placeholders:
            lines.append("")
            lines.append(rf"\section{{{clean_sec_title}}}")
            for blk in para_blocks:
                lines.append("")
                lines.append(blk)

    lines.append("")
    lines.append(r"\end{document}")
    return "\n".join(lines) + "\n"


def slugify_filename(title: str, fallback: str = "paper") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return slug[:64] or fallback
