"""Structured Markdown and JSON outline importer and full outline JSON exporter."""

from __future__ import annotations

import json
import re
import textwrap
from typing import Any

from .db import ValidationError
from .text_metrics import split_academic_sentences

_THESIS_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Thesis\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_AUTHOR_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Author\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_JOB_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Job\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_EXAMPLE_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Example\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_DRAFT_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Draft\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)

_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$")
_H2_RE = re.compile(r"^\s*##\s+(.+?)\s*$")
_H3_RE = re.compile(r"^\s*###\s+(.+?)\s*$")
_H4_RE = re.compile(r"^\s*####\s+(.+?)\s*$")
_BULLET_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_PARA_HEADING_PREFIX_RE = re.compile(
    r"^(?:"
    r"(?:Paragraph|Para\.?)\s+\d+(?:\.\d+)*(?:\s*[:\u2013\u2014]\s*|\.(?=\s)\s*|\s+-\s+)"
    r"|(?:Paragraph|Para)(?:\s*[:\u2013\u2014]\s*|\s+-\s+)"
    r"|Para\.\s*(?:[:\u2013\u2014]\s*|-\s+)?"
    r")(.+)$",
    re.IGNORECASE,
)
_BARE_PARA_HEADING_RE = re.compile(
    r"^(?:Paragraph|Para\.?)(?:\s+\d+(?:\.\d+)*)?\s*$",
    re.IGNORECASE,
)
_PART_HEADING_PREFIX_RE = re.compile(
    r"^(?:"
    r"\[Part(?:\s+\d+(?:\.\d+)*)?\]\s*(?:[:.\-\u2013\u2014]\s*)?"
    r"|Part\s+\d+(?:\.\d+)*(?:\s*[:\u2013\u2014]\s*|\.(?=\s)\s*|\s+-\s+)"
    r"|Part(?:\s*[:\u2013\u2014]\s*|\s+-\s+)"
    r")(.+)$",
    re.IGNORECASE,
)
_BARE_PART_HEADING_RE = re.compile(
    r"^(?:Part(?:\s+\d+(?:\.\d+)*)?|\[Part(?:\s+\d+(?:\.\d+)*)?\])\s*$",
    re.IGNORECASE,
)


def parse_outline(content: str | dict[str, Any], fmt: str = "auto") -> dict[str, Any]:
    """Parse a JSON or Markdown outline into `{title, thesis, author, sections: [...]}`."""
    mode = (fmt or "auto").strip().lower()
    if mode not in ("auto", "json", "markdown"):
        raise ValidationError(f"Unsupported outline import format '{fmt}'. Expected auto, json, or markdown.")

    if isinstance(content, dict):
        return _normalize_json_tree(content)

    if not isinstance(content, str) or not content.strip():
        raise ValidationError("Outline content cannot be empty.")

    raw = content.strip()
    if mode == "json" or (mode == "auto" and raw.startswith("{")):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            if mode == "json":
                raise ValidationError(f"Invalid JSON outline: {exc.msg}") from exc
            return _parse_markdown_outline(raw)
        if not isinstance(parsed, dict):
            raise ValidationError("JSON outline root must be an object.")
        return _normalize_json_tree(parsed)

    return _parse_markdown_outline(raw)


def _normalize_json_tree(data: dict[str, Any]) -> dict[str, Any]:
    root = data.get("paper") if isinstance(data.get("paper"), dict) else data
    title = str(root.get("title") or data.get("title") or "").strip()
    if not title:
        raise ValidationError("JSON outline must include a non-empty 'title'.")
    thesis = str(root.get("thesis") or data.get("thesis") or "").strip()
    author = str(root.get("author") or data.get("author") or "").strip()

    raw_sections = data.get("sections")
    if raw_sections is None and isinstance(data.get("paper"), dict):
        raw_sections = data["paper"].get("sections")
    if not isinstance(raw_sections, list):
        raise ValidationError("JSON outline must include a 'sections' array.")

    sections_out: list[dict[str, Any]] = []
    for s_idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            raise ValidationError(f"Section at index {s_idx} must be an object.")
        sec_title = str(sec.get("title") or f"{s_idx + 1}. Section {s_idx + 1}").strip()
        sec_job = str(sec.get("job") or "").strip()
        raw_paras = sec.get("paragraphs")
        if raw_paras is None:
            raw_paras = []
        if not isinstance(raw_paras, list):
            raise ValidationError(f"Section '{sec_title}' paragraphs must be an array.")

        paras_out: list[dict[str, Any]] = []
        for p_idx, para in enumerate(raw_paras):
            if not isinstance(para, dict):
                raise ValidationError(f"Paragraph {p_idx} in '{sec_title}' must be an object.")
            para_job = str(para.get("job") or "").strip()
            raw_parts = para.get("parts")
            if raw_parts is None:
                raw_parts = []
            if not isinstance(raw_parts, list):
                raise ValidationError(f"Paragraph {p_idx} parts in '{sec_title}' must be an array.")

            parts_out: list[dict[str, Any]] = []
            for pt_idx, pt in enumerate(raw_parts):
                if isinstance(pt, str):
                    parts_out.append({"job": pt.strip(), "example_text": "", "draft_text": ""})
                elif isinstance(pt, dict):
                    parts_out.append(
                        {
                            "job": str(pt.get("job") or "").strip(),
                            "example_text": str(pt.get("example_text") or pt.get("example") or "").strip(),
                            "draft_text": str(pt.get("draft_text") or pt.get("draft") or "").strip(),
                        }
                    )
                else:
                    raise ValidationError(f"Part {pt_idx} in paragraph {p_idx} must be an object or string.")
            if not parts_out:
                parts_out.append({"job": para_job or "Develop this paragraph's argument.", "example_text": "", "draft_text": ""})
            paras_out.append({"job": para_job, "parts": parts_out})

        if not paras_out:
            paras_out.append(
                {
                    "job": sec_job or f"Develop {sec_title}.",
                    "parts": [{"job": sec_job or f"Open {sec_title}.", "example_text": "", "draft_text": ""}],
                }
            )
        sections_out.append({"title": sec_title, "job": sec_job, "paragraphs": paras_out})

    if not sections_out:
        raise ValidationError("Outline must define at least one section.")

    return {
        "title": title,
        "thesis": thesis,
        "author": author,
        "sections": sections_out,
    }


def _parse_markdown_outline(raw: str) -> dict[str, Any]:
    title = ""
    thesis = ""
    author = ""
    sections: list[dict[str, Any]] = []
    cur_section: dict[str, Any] | None = None
    cur_para: dict[str, Any] | None = None
    cur_part: dict[str, Any] | None = None
    active_scope = "paper"

    for raw_line in raw.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue

        m_h1 = _H1_RE.match(line)
        if m_h1 and not title:
            title = m_h1.group(1).strip()
            active_scope = "paper"
            continue

        m_h2 = _H2_RE.match(line)
        if m_h2:
            cur_section = {
                "title": m_h2.group(1).strip(),
                "job": "",
                "paragraphs": [],
            }
            sections.append(cur_section)
            cur_para = None
            cur_part = None
            active_scope = "section"
            continue

        m_h3 = _H3_RE.match(line)
        if m_h3:
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            heading_text = m_h3.group(1).strip()
            m_pjob = _PARA_HEADING_PREFIX_RE.match(heading_text)
            if m_pjob:
                para_job = m_pjob.group(1).strip()
            elif _BARE_PARA_HEADING_RE.match(heading_text):
                para_job = ""
            else:
                para_job = heading_text
            cur_para = {"job": para_job, "parts": []}
            cur_section["paragraphs"].append(cur_para)
            cur_part = None
            active_scope = "paragraph"
            continue

        m_h4 = _H4_RE.match(line)
        if m_h4:
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            if cur_para is None:
                cur_para = {"job": cur_section["job"] or "", "parts": []}
                cur_section["paragraphs"].append(cur_para)
            h4_text = m_h4.group(1).strip()
            m_pt = _PART_HEADING_PREFIX_RE.match(h4_text)
            if m_pt:
                pt_job = m_pt.group(1).strip()
            elif _BARE_PART_HEADING_RE.match(h4_text):
                pt_job = ""
            else:
                pt_job = h4_text
            cur_part = {"job": pt_job, "example_text": "", "draft_text": ""}
            cur_para["parts"].append(cur_part)
            active_scope = "part"
            continue

        m_thesis = _THESIS_LINE_RE.match(line)
        if m_thesis and active_scope == "paper":
            thesis = m_thesis.group(1).strip()
            continue

        m_author = _AUTHOR_LINE_RE.match(line)
        if m_author and active_scope == "paper":
            author = m_author.group(1).strip()
            continue

        m_example = _EXAMPLE_LINE_RE.match(line)
        if m_example and cur_part is not None:
            cur_part["example_text"] = m_example.group(1).strip()
            continue

        m_draft = _DRAFT_LINE_RE.match(line)
        if m_draft and cur_part is not None:
            cur_part["draft_text"] = m_draft.group(1).strip()
            continue

        m_job = _JOB_LINE_RE.match(line)
        if m_job:
            job_val = m_job.group(1).strip()
            # Distinguish `- Job: ...` as a Part bullet under a paragraph when paragraph already has a job,
            # vs metadata `Job: ...` directly under a section/paragraph/part heading.
            is_bullet = bool(_BULLET_RE.match(line))
            if active_scope == "section" and cur_section is not None and not cur_section["job"] and not is_bullet:
                cur_section["job"] = job_val
                continue
            if active_scope == "paragraph" and cur_para is not None and not cur_para["job"] and not is_bullet:
                cur_para["job"] = job_val
                continue
            if active_scope == "part" and cur_part is not None and not cur_part["job"] and not is_bullet:
                cur_part["job"] = job_val
                continue
            # Otherwise treat `- Job: ...` under a paragraph/section as a new Part box!
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            if cur_para is None:
                cur_para = {"job": cur_section["job"] or "", "parts": []}
                cur_section["paragraphs"].append(cur_para)
            cur_part = {"job": job_val, "example_text": "", "draft_text": ""}
            cur_para["parts"].append(cur_part)
            active_scope = "part"
            continue

        m_bullet = _BULLET_RE.match(line)
        if m_bullet:
            bullet_text = m_bullet.group(2).strip()
            m_pt_prefix = _PART_HEADING_PREFIX_RE.match(bullet_text)
            if m_pt_prefix:
                bullet_text = m_pt_prefix.group(1).strip()
            if cur_section is None:
                cur_section = {"title": "1. Section 1", "job": "", "paragraphs": []}
                sections.append(cur_section)
            if cur_para is None:
                cur_para = {"job": cur_section["job"] or "", "parts": []}
                cur_section["paragraphs"].append(cur_para)
            cur_part = {"job": bullet_text, "example_text": "", "draft_text": ""}
            cur_para["parts"].append(cur_part)
            active_scope = "part"
            continue

        # Fallback: first non-empty line before any headings becomes paper title if no `# Title` was used.
        if not title and not sections:
            title = line.strip()

    if not title:
        title = "Imported Philosophy Outline"
    if not sections:
        raise ValidationError(
            "Markdown outline did not contain any sections or parts. Use `## Section Title`, `### Paragraph`, and `- Part job` bullets."
        )

    return _normalize_json_tree(
        {
            "title": title,
            "thesis": thesis,
            "author": author,
            "sections": sections,
        }
    )


_RAW_TITLE_LINE_RE = re.compile(r"^\s*(?:[-*>]+\s*)?\*{0,2}Title\*{0,2}\s*:\*{0,2}\s*(.+)$", re.IGNORECASE)
_RAW_SECTION_LABEL_RE = re.compile(
    r"^(?i:Section|Sec\.?)\s+"
    r"(?:(?:X{0,3}(?:IX|IV|V?I{1,3})|X{1,3}(?:IX|IV|V?I{0,3}))|\d+(?:\.\d+)*)"
    r"(?:\s*[:.)]\s*|\s+[\-\u2013\u2014]\s+|\s+|$)(.*)$"
)
_RAW_ROMAN_UPPER_RE = re.compile(
    r"^((?:X{0,3})(?:IX|IV|V?I{0,3}))\s*([.):]|[\-\u2013\u2014])\s+(.+)$"
)
_RAW_DECIMAL_SUB_RE = re.compile(r"^(\d+\.\d+(?:\.\d+)*)\s*[.):\-\u2013\u2014]?\s+(.+)$")
_RAW_NUMBER_RE = re.compile(r"^(\d+)\s*[.):]\s+(.+)$")
_RAW_ALPHA_UPPER_RE = re.compile(r"^([A-Z])\s*([.):])\s+(.+)$")
_SCHOLAR_SURNAME_PART = r"(?:(?:van|von|de|del|della|du|la|le|di|da)\s+)?[A-Z][a-zA-Z'\-\u2019]+"
_SCHOLAR_INITIAL_BODY_RE = re.compile(
    r"^(?:"
    r"[A-Z]\.\s+[A-Z]"
    rf"|{_SCHOLAR_SURNAME_PART}(?:\s+{_SCHOLAR_SURNAME_PART})?"
    rf"(?:\s*,\s*(?:[A-Z]\.\s+)*{_SCHOLAR_SURNAME_PART}(?:\s+{_SCHOLAR_SURNAME_PART})?)*"
    rf"(?:\s+et\s+al\.|\s*,?\s*(?:and|&)\s+(?:[A-Z]\.\s+)*{_SCHOLAR_SURNAME_PART}(?:\s+{_SCHOLAR_SURNAME_PART})?)?"
    r"\s*[\(\[]\d{4}[a-z]?(?:[,;)\]\s/\-\u2013])"
    r")"
)
_RAW_ROMAN_LOWER_RE = re.compile(r"^((?:x{0,2})(?:ix|iv|v?i{1,3}))\s*[.):]\s+(.+)$")
_RAW_ALPHA_LOWER_RE = re.compile(r"^([a-z])\s*([.):])\s+(.+)$")
_SCHOLAR_LOCATOR_PAGE_BODY_RE = re.compile(r"^(?:\d+|[ivxlcdm]+(?:\s|[,.;:\-\u2013]|$))", re.IGNORECASE)
_SCHOLAR_LOCATOR_CIRCA_BODY_RE = re.compile(r"^\d+")
_SCHOLAR_LOCATOR_VIDE_BODY_RE = re.compile(r"^(?:supra|infra)\b", re.IGNORECASE)
_RAW_BULLET_RE = re.compile(r"^(?:[-*+\u2022\u2013\u2014])\s+(.+)$")
_RAW_PARA_LABEL_RE = re.compile(
    r"^(?:"
    r"(?:Paragraph|Para\.?)\s+\d+(?:\.\d+)*(?:\s*[:.)]\s*|\s+[\-\u2013\u2014]\s+)"
    r"|P\d+(?:\.\d+)*(?:\s*[:.)]\s*|\s+[\-\u2013\u2014]\s+)"
    r"|(?:Paragraph|Para\.?)(?:\s*:\s*|\s+[\-\u2013\u2014]\s+)"
    r")(.*)$",
    re.IGNORECASE,
)


def summarize_outline_tree(tree: dict[str, Any]) -> dict[str, int]:
    """Return section, paragraph, and part counts for a normalized outline tree."""
    sections = tree.get("sections") or []
    para_count = 0
    part_count = 0
    for sec in sections:
        paras = sec.get("paragraphs") or []
        para_count += len(paras)
        for para in paras:
            part_count += len(para.get("parts") or [])
    return {
        "section_count": len(sections),
        "paragraph_count": para_count,
        "part_count": part_count,
    }


def validate_strict_outline_tree(
    data: Any,
    *,
    fallback_title: str = "Parsed Philosophy Outline",
) -> dict[str, Any]:
    """Strictly validate an AI-generated or preview-edited outline tree before normalizing."""
    if not isinstance(data, dict):
        raise ValidationError("Parsed outline tree must be a JSON object.")

    raw_sections = data.get("sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        raise ValidationError("Parsed outline must contain a non-empty 'sections' array.")

    for s_idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            raise ValidationError(f"Section {s_idx} must be an object.")
        if not isinstance(sec.get("title"), str) or not sec["title"].strip():
            raise ValidationError(f"Section {s_idx} is missing a non-empty 'title'.")
        raw_paras = sec.get("paragraphs")
        if not isinstance(raw_paras, list) or not raw_paras:
            raise ValidationError(f"Section '{sec['title']}' must contain a non-empty 'paragraphs' array.")
        for p_idx, para in enumerate(raw_paras):
            if not isinstance(para, dict):
                raise ValidationError(f"Paragraph {p_idx} in '{sec['title']}' must be an object.")
            raw_parts = para.get("parts")
            if not isinstance(raw_parts, list) or not raw_parts:
                raise ValidationError(
                    f"Paragraph {p_idx} in '{sec['title']}' must contain a non-empty 'parts' array."
                )
            for pt_idx, pt in enumerate(raw_parts):
                if isinstance(pt, str):
                    if not pt.strip():
                        raise ValidationError(f"Part {pt_idx} in paragraph {p_idx} cannot be empty.")
                elif isinstance(pt, dict):
                    job_val = pt.get("job")
                    if not isinstance(job_val, str) or not job_val.strip():
                        raise ValidationError(
                            f"Part {pt_idx} in paragraph {p_idx} is missing a non-empty 'job'."
                        )
                else:
                    raise ValidationError(
                        f"Part {pt_idx} in paragraph {p_idx} must be an object or non-empty string."
                    )

    payload = dict(data)
    if not str(payload.get("title") or "").strip():
        payload["title"] = (fallback_title or "").strip() or "Parsed Philosophy Outline"
    return _normalize_json_tree(payload)


def _prose_block_to_parts(block: str) -> list[dict[str, str]]:
    """Convert an unstructured prose note block into atomic 1–2 sentence Part jobs."""
    clean = " ".join(block.split()).strip()
    if not clean:
        return []
    sentences = split_academic_sentences(clean)
    if not sentences:
        return [{"job": clean, "example_text": "", "draft_text": ""}]

    # Keep each Part crisp (1 sentence each, or pair sentences when a prose note is long).
    if len(sentences) <= 5:
        return [{"job": s, "example_text": "", "draft_text": ""} for s in sentences]

    parts: list[dict[str, str]] = []
    for idx in range(0, len(sentences), 2):
        chunk = " ".join(sentences[idx : idx + 2]).strip()
        if chunk:
            parts.append({"job": chunk, "example_text": "", "draft_text": ""})
    return parts


def _summarize_paragraph_job(parts: list[dict[str, Any]], fallback: str = "") -> str:
    if fallback.strip():
        return fallback.strip()
    if not parts:
        return "Develop this paragraph's argument."
    first_job = str(parts[0].get("job") or "").strip()
    if len(parts) == 1:
        return first_job
    snippet = first_job[:110].rstrip(" ,;:")
    return snippet if snippet else "Develop this paragraph's argument."


def _classify_messy_line(raw_line: str) -> tuple[int, str, str, str]:
    """Return `(indent, marker_kind, raw_label, text)` for a non-empty line."""
    expanded = raw_line.expandtabs(4)
    stripped = expanded.lstrip(" ")
    indent = len(expanded) - len(stripped)
    text = stripped.strip()

    m_h2 = _H2_RE.match(stripped)
    if m_h2:
        return indent, "h2", "", m_h2.group(1).strip()
    m_h3 = _H3_RE.match(stripped)
    if m_h3:
        h3_txt = m_h3.group(1).strip()
        m_pjob = _PARA_HEADING_PREFIX_RE.match(h3_txt)
        if m_pjob:
            h3_txt = m_pjob.group(1).strip()
        elif _BARE_PARA_HEADING_RE.match(h3_txt):
            h3_txt = ""
        return indent, "h3", "", h3_txt
    m_h4 = _H4_RE.match(stripped)
    if m_h4:
        h4_txt = m_h4.group(1).strip()
        m_pt = _PART_HEADING_PREFIX_RE.match(h4_txt)
        if m_pt:
            h4_txt = m_pt.group(1).strip()
        elif _BARE_PART_HEADING_RE.match(h4_txt):
            h4_txt = ""
        return indent, "h4", "", h4_txt

    m_sec = _RAW_SECTION_LABEL_RE.match(text)
    if m_sec and indent <= 2:
        return indent, "section_label", "", text

    m_para = _RAW_PARA_LABEL_RE.match(text)
    if m_para:
        return indent, "para_label", "", (m_para.group(1).strip() or text)

    m_rom_u = _RAW_ROMAN_UPPER_RE.match(text)
    if m_rom_u and m_rom_u.group(1):
        roman = m_rom_u.group(1)
        delim = m_rom_u.group(2)
        body = m_rom_u.group(3).strip()
        is_scholar_init = (
            len(roman) == 1
            and delim == "."
            and (
                bool(_SCHOLAR_INITIAL_BODY_RE.match(body))
                or (indent == 0 and len(split_academic_sentences(body)) >= 2)
            )
        )
        # Single-letter Roman numerals (I, V, X) are top-level sections only at indent 0;
        # indented single letters ('  C.', '  D.', '  I.') classify as alpha_upper paragraphs.
        if body and not is_scholar_init and (len(roman) > 1 or indent == 0):
            return indent, "roman_upper", f"{roman}.", f"{roman}. {body}"

    m_dec = _RAW_DECIMAL_SUB_RE.match(text)
    if m_dec:
        return indent, "decimal_sub", m_dec.group(1), m_dec.group(2).strip()

    m_alpha_u = _RAW_ALPHA_UPPER_RE.match(text)
    if m_alpha_u:
        letter = m_alpha_u.group(1)
        delim = m_alpha_u.group(2)
        body = m_alpha_u.group(3).strip()
        if delim == "." and (
            _SCHOLAR_INITIAL_BODY_RE.match(body)
            or (indent == 0 and len(split_academic_sentences(body)) >= 2)
        ):
            return indent, "prose", "", text
        return indent, "alpha_upper", f"{letter}.", body

    m_num = _RAW_NUMBER_RE.match(text)
    if m_num:
        return indent, "number", f"{m_num.group(1)}.", m_num.group(2).strip()

    m_rom_l = _RAW_ROMAN_LOWER_RE.match(text)
    if m_rom_l and m_rom_l.group(1):
        return indent, "roman_lower", f"{m_rom_l.group(1)}.", m_rom_l.group(2).strip()

    m_alpha_l = _RAW_ALPHA_LOWER_RE.match(text)
    if m_alpha_l:
        letter = m_alpha_l.group(1)
        delim = m_alpha_l.group(2)
        body = m_alpha_l.group(3).strip()
        if delim == "." and (
            (letter in ("p", "n") and _SCHOLAR_LOCATOR_PAGE_BODY_RE.match(body))
            or (letter == "c" and _SCHOLAR_LOCATOR_CIRCA_BODY_RE.match(body))
            or (letter == "v" and _SCHOLAR_LOCATOR_VIDE_BODY_RE.match(body))
        ):
            return indent, "prose", "", text
        return indent, "alpha_lower", f"{letter}.", body

    m_bul = _RAW_BULLET_RE.match(text)
    if m_bul:
        b_txt = m_bul.group(1).strip()
        m_job_bul = _JOB_LINE_RE.match(b_txt)
        if m_job_bul:
            b_txt = m_job_bul.group(1).strip()
        else:
            m_pt = _PART_HEADING_PREFIX_RE.match(b_txt)
            if m_pt:
                b_txt = m_pt.group(1).strip()
        return indent, "bullet", "-", b_txt

    # Short colon-terminated heading at top level (e.g., "Introduction:" or "OBJECTIONS:")
    if indent == 0 and text.endswith(":") and 3 <= len(text) <= 84 and ". " not in text[:-1]:
        return indent, "heading_colon", "", text[:-1].strip()

    return indent, "prose", "", text


def _collect_leaf_parts(node: dict[str, Any]) -> list[dict[str, str]]:
    """Flatten a node (and any deeper descendants/prose) into Part dicts."""
    parts: list[dict[str, str]] = []
    children = node.get("children") or []
    prose_blocks = node.get("prose_blocks") or []

    if children:
        if node.get("draft_text") or node.get("example_text"):
            parts.append(
                {
                    "job": (node.get("job") or node.get("text") or "").strip() or "Develop this step.",
                    "example_text": node.get("example_text", ""),
                    "draft_text": node.get("draft_text", ""),
                }
            )
        for blk in prose_blocks:
            parts.extend(_prose_block_to_parts(blk))
        for ch in children:
            parts.extend(_collect_leaf_parts(ch))
        if not parts and node.get("text"):
            parts.append(
                {
                    "job": node["job"] or node["text"],
                    "example_text": node.get("example_text", ""),
                    "draft_text": node.get("draft_text", ""),
                }
            )
        return parts

    if prose_blocks:
        if node.get("text"):
            parts.append(
                {
                    "job": node["job"] or node["text"],
                    "example_text": node.get("example_text", ""),
                    "draft_text": node.get("draft_text", ""),
                }
            )
        for blk in prose_blocks:
            parts.extend(_prose_block_to_parts(blk))
        return parts

    job_text = (node.get("job") or node.get("text") or "").strip()
    if job_text or node.get("draft_text"):
        parts.append(
            {
                "job": job_text or "Develop this step.",
                "example_text": node.get("example_text", ""),
                "draft_text": node.get("draft_text", ""),
            }
        )
    return parts


def _is_strict_markdown_only(raw: str) -> bool:
    """Return True iff every non-empty body line is handled natively by `_parse_markdown_outline`."""
    in_body = False
    has_title = False
    has_part = False
    for raw_line in raw.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if _H1_RE.match(line):
            if not in_body and not has_title:
                has_title = True
                continue
            return False
        if _H2_RE.match(line) or _H3_RE.match(line):
            in_body = True
            has_part = False
            continue
        if _H4_RE.match(line):
            in_body = True
            has_part = True
            continue
        if not in_body and _RAW_TITLE_LINE_RE.match(line):
            return False
        if not in_body and (_THESIS_LINE_RE.match(line) or _AUTHOR_LINE_RE.match(line)):
            continue
        if _EXAMPLE_LINE_RE.match(line) or _DRAFT_LINE_RE.match(line):
            if has_part:
                continue
            return False
        if _JOB_LINE_RE.match(line):
            if _BULLET_RE.match(line):
                in_body = True
                has_part = True
            continue
        if _BULLET_RE.match(line):
            in_body = True
            has_part = True
            continue
        if not in_body and not has_title and len(split_academic_sentences(line)) <= 1:
            has_title = True
            continue
        # Plain prose or Roman/alpha markers would be dropped by `_parse_markdown_outline`.
        return False
    return True


def parse_raw_outline_deterministic(
    raw_text: str | dict[str, Any],
    *,
    fallback_title: str = "Parsed Philosophy Outline",
) -> dict[str, Any]:
    """Deterministically parse messy raw outlines (Roman numerals, numbered/indented bullets, prose notes)."""
    if isinstance(raw_text, dict):
        return validate_strict_outline_tree(raw_text, fallback_title=fallback_title)

    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValidationError("Raw outline text cannot be empty.")

    stripped_all = raw_text.strip()
    if stripped_all.startswith("{"):
        try:
            parsed_json = json.loads(stripped_all)
        except json.JSONDecodeError:
            parsed_json = None
        if isinstance(parsed_json, dict) and isinstance(parsed_json.get("sections"), list):
            return _normalize_json_tree(parsed_json)

    # Delegate cleanly to the strict Markdown parser only when no prose/Roman/alpha lines would be dropped.
    has_h2 = bool(re.search(r"^\s*##\s+", stripped_all, re.MULTILINE))
    has_h3_or_bullet = bool(
        re.search(r"^\s*(?:###\s+|####\s+|[-*+]\s+|\d+[.)]\s+)", stripped_all, re.MULTILINE)
    )
    if has_h2 and has_h3_or_bullet and _is_strict_markdown_only(stripped_all):
        try:
            md_parsed = _parse_markdown_outline(stripped_all)
            if md_parsed["title"] == "Imported Philosophy Outline" and fallback_title.strip():
                md_parsed["title"] = fallback_title.strip()
            return md_parsed
        except ValidationError:
            pass

    normalized_raw = textwrap.dedent(raw_text.expandtabs(4))
    title = ""
    thesis = ""
    author = ""
    tokens: list[dict[str, Any]] = []
    blank_before = False
    started_body = False

    for raw_line in normalized_raw.splitlines():
        if not raw_line.strip():
            blank_before = True
            continue

        line = raw_line.rstrip()
        if not started_body:
            m_h1 = _H1_RE.match(line)
            if m_h1 and not title:
                title = m_h1.group(1).strip()
                blank_before = False
                continue
            m_title = _RAW_TITLE_LINE_RE.match(line)
            if m_title and not title:
                title = m_title.group(1).strip()
                blank_before = False
                continue
            m_thesis = _THESIS_LINE_RE.match(line)
            if m_thesis and not thesis:
                thesis = m_thesis.group(1).strip()
                blank_before = False
                continue
            m_author = _AUTHOR_LINE_RE.match(line)
            if m_author and not author:
                author = m_author.group(1).strip()
                blank_before = False
                continue

        # Inline metadata lines attached to the most recent node (Job / Example / Draft)
        m_job = _JOB_LINE_RE.match(line)
        if m_job and not _RAW_BULLET_RE.match(line.strip()):
            tokens.append({"kind": "meta_job", "text": m_job.group(1).strip(), "blank_before": blank_before})
            blank_before = False
            continue
        m_ex = _EXAMPLE_LINE_RE.match(line)
        if m_ex:
            tokens.append({"kind": "meta_example", "text": m_ex.group(1).strip(), "blank_before": blank_before})
            blank_before = False
            continue
        m_dr = _DRAFT_LINE_RE.match(line)
        if m_dr:
            tokens.append({"kind": "meta_draft", "text": m_dr.group(1).strip(), "blank_before": blank_before})
            blank_before = False
            continue

        indent, kind, label, text = _classify_messy_line(line)
        # Keep unindented single-letter 'I.', 'V.', 'X.' inside an active alphabetical run
        # (H. -> I., U. -> V., W. -> X.), even across intervening child bullets/prose.
        if kind == "roman_upper" and len(label) == 2 and label[0] in ("I", "V", "X"):
            last_alpha_letter = ""
            for prev_tok in reversed(tokens):
                prev_kind = prev_tok["kind"]
                if prev_kind in ("h2", "section_label", "roman_upper", "heading_colon"):
                    break
                if prev_kind == "alpha_upper" and prev_tok.get("indent") == indent:
                    prev_lbl = prev_tok.get("label") or ""
                    if prev_lbl:
                        last_alpha_letter = prev_lbl[0]
                    break
            if last_alpha_letter and ord(label[0]) == ord(last_alpha_letter) + 1:
                kind = "alpha_upper"
                prefix = f"{label} "
                if text.startswith(prefix):
                    text = text[len(prefix) :].strip()
        started_body = True
        tokens.append(
            {
                "indent": indent,
                "kind": kind,
                "label": label,
                "text": text,
                "blank_before": blank_before,
            }
        )
        blank_before = False

    resolved_title = title or (fallback_title or "").strip() or "Parsed Philosophy Outline"

    # Pure prose notes (no structural markers at all)
    structural_tokens = [t for t in tokens if t["kind"] not in ("prose", "meta_job", "meta_example", "meta_draft")]
    if not structural_tokens:
        prose_items: list[dict[str, str]] = []
        for t in tokens:
            tkind = t["kind"]
            if tkind == "prose":
                if not prose_items or t["blank_before"]:
                    prose_items.append({"prose": t["text"], "job": "", "example_text": "", "draft_text": ""})
                elif prose_items[-1]["prose"]:
                    prose_items[-1]["prose"] = f"{prose_items[-1]['prose']} {t['text']}"
                else:
                    prose_items[-1]["prose"] = t["text"]
            elif tkind == "meta_job":
                if not prose_items or (t["blank_before"] and prose_items[-1]["job"]):
                    prose_items.append({"prose": "", "job": t["text"], "example_text": "", "draft_text": ""})
                elif not prose_items[-1]["job"]:
                    prose_items[-1]["job"] = t["text"]
            elif tkind == "meta_example":
                if not prose_items or (t["blank_before"] and prose_items[-1]["example_text"]):
                    prose_items.append({"prose": "", "job": "", "example_text": t["text"], "draft_text": ""})
                else:
                    prose_items[-1]["example_text"] = t["text"]
            elif tkind == "meta_draft":
                if not prose_items or (t["blank_before"] and prose_items[-1]["draft_text"]):
                    prose_items.append({"prose": "", "job": "", "example_text": "", "draft_text": t["text"]})
                else:
                    prose_items[-1]["draft_text"] = t["text"]
        if not prose_items:
            raise ValidationError("Raw outline did not contain parseable text.")

        sections_prose: list[dict[str, Any]] = []
        cur_sec: dict[str, Any] | None = None
        for idx, item in enumerate(prose_items):
            blk = item["prose"].strip()
            has_meta = bool(item["job"] or item["example_text"] or item["draft_text"])
            sents = split_academic_sentences(blk) if blk else []
            is_heading_candidate = (
                bool(blk)
                and not has_meta
                and len(prose_items) > 1
                and len(sents) == 1
                and len(blk) <= 85
                and not blk.endswith((".", "?", "!"))
                and idx + 1 < len(prose_items)
            )
            if is_heading_candidate:
                cur_sec = {"title": blk, "job": "", "paragraphs": []}
                sections_prose.append(cur_sec)
                continue
            if cur_sec is None:
                cur_sec = {"title": f"1. {resolved_title}", "job": "", "paragraphs": []}
                sections_prose.append(cur_sec)
            if blk:
                parts = _prose_block_to_parts(blk)
                if parts:
                    if item["example_text"]:
                        parts[-1]["example_text"] = item["example_text"]
                    if item["draft_text"]:
                        parts[-1]["draft_text"] = item["draft_text"]
            else:
                parts = [
                    {
                        "job": item["job"] or "Develop this step.",
                        "example_text": item["example_text"],
                        "draft_text": item["draft_text"],
                    }
                ]
            cur_sec["paragraphs"].append(
                {
                    "job": _summarize_paragraph_job(parts, fallback=item["job"]),
                    "parts": parts,
                }
            )
        return _normalize_json_tree(
            {
                "title": resolved_title,
                "thesis": thesis,
                "author": author,
                "sections": sections_prose,
            }
        )

    # Build hierarchical forest from structural tokens + attached prose/metadata
    explicit_sec_kinds = {"h2", "section_label", "roman_upper", "heading_colon"}
    explicit_para_kinds = {"h3", "para_label", "decimal_sub", "alpha_upper"}
    has_explicit_sections = any(t["kind"] in explicit_sec_kinds for t in structural_tokens)

    # Tier rank for non-indent structural hierarchy (lower = higher in tree)
    def marker_tier(kind: str) -> int:
        if kind in explicit_sec_kinds:
            return 0
        if kind in explicit_para_kinds:
            return 1
        if kind in ("h4", "roman_lower", "alpha_lower"):
            return 2
        return 3  # bullet / number -> guided by indentation and enclosing explicit tiers

    roots: list[dict[str, Any]] = []
    # Stack holds tuples of (node, tier, indent)
    stack: list[tuple[dict[str, Any], int, int]] = []
    last_node: dict[str, Any] | None = None
    leading_prose: list[str] = []

    for tok in tokens:
        kind = tok["kind"]
        if kind == "meta_job":
            if last_node is not None and not last_node["job"]:
                last_node["job"] = tok["text"]
            continue
        if kind == "meta_example":
            if last_node is not None:
                last_node["example_text"] = tok["text"]
            continue
        if kind == "meta_draft":
            if last_node is not None:
                last_node["draft_text"] = tok["text"]
            continue
        if kind == "prose":
            if last_node is None:
                if not leading_prose or tok["blank_before"]:
                    leading_prose.append(tok["text"])
                else:
                    leading_prose[-1] = f"{leading_prose[-1]} {tok['text']}"
            else:
                blocks = last_node["prose_blocks"]
                if not blocks or tok["blank_before"]:
                    blocks.append(tok["text"])
                else:
                    blocks[-1] = f"{blocks[-1]} {tok['text']}"
            continue

        indent = int(tok["indent"])
        tier = marker_tier(kind)
        node = {
            "kind": kind,
            "label": tok["label"],
            "text": tok["text"],
            "job": "",
            "example_text": "",
            "draft_text": "",
            "blank_before": bool(tok["blank_before"]),
            "children": [],
            "prose_blocks": [],
        }

        if tier == 0:
            stack.clear()
            roots.append(node)
            stack.append((node, 0, indent))
            last_node = node
            continue

        if tier == 1:
            while stack and stack[-1][1] >= 1:
                top_node, top_tier, top_indent = stack[-1]
                if (
                    top_tier == 3
                    and not has_explicit_sections
                    and top_node["kind"] == "number"
                    and top_indent == 0
                ):
                    break
                stack.pop()
            if stack:
                stack[-1][0]["children"].append(node)
            else:
                roots.append(node)
            stack.append((node, 1, indent))
            last_node = node
            continue

        if tier == 2:
            while stack and (stack[-1][1] >= 2 and stack[-1][2] >= indent):
                stack.pop()
            if stack:
                stack[-1][0]["children"].append(node)
            else:
                roots.append(node)
            stack.append((node, 2, indent))
            last_node = node
            continue

        # Indentation-driven markers (`bullet`, `number`)
        while stack:
            _, top_tier, top_indent = stack[-1]
            # Never pop an explicit higher section/paragraph header when item is below it,
            # unless this is an indent-0 numbered header in a document without explicit Roman/H2 sections.
            if top_tier in (0, 1):
                if kind == "number" and indent == 0 and not has_explicit_sections and top_tier == 1:
                    stack.pop()
                    continue
                break
            if top_indent >= indent:
                stack.pop()
            else:
                break

        if stack:
            stack[-1][0]["children"].append(node)
        else:
            roots.append(node)
        stack.append((node, 3, indent))
        last_node = node

    # Convert forest into normalized Sections -> Paragraphs -> Parts
    sections_out: list[dict[str, Any]] = []

    if leading_prose:
        lead_paras = [
            {"job": _summarize_paragraph_job(_prose_block_to_parts(blk)), "parts": _prose_block_to_parts(blk)}
            for blk in leading_prose
            if blk.strip()
        ]
        if lead_paras:
            sections_out.append({"title": "1. Introduction", "job": "", "paragraphs": lead_paras})

    all_flat_items = (
        not has_explicit_sections
        and roots
        and all(not r["children"] and not r["prose_blocks"] for r in roots)
    )
    all_explicit_para_roots = (
        not has_explicit_sections
        and roots
        and all(r["kind"] in explicit_para_kinds for r in roots)
    )

    if all_flat_items:
        # Group flat bullet/number items by blank lines into Paragraphs under a single Section.
        para_groups: list[list[dict[str, Any]]] = []
        for r in roots:
            if not para_groups or r["blank_before"]:
                para_groups.append([r])
            else:
                para_groups[-1].append(r)
        paras_flat: list[dict[str, Any]] = []
        for grp in para_groups:
            parts = [
                {
                    "job": (item["job"] or item["text"]).strip(),
                    "example_text": item["example_text"],
                    "draft_text": item["draft_text"],
                }
                for item in grp
            ]
            paras_flat.append({"job": _summarize_paragraph_job(parts), "parts": parts})
        sections_out.append(
            {
                "title": f"{len(sections_out) + 1}. {resolved_title}",
                "job": "",
                "paragraphs": paras_flat,
            }
        )
    elif all_explicit_para_roots:
        paras_wrapped: list[dict[str, Any]] = []
        for ch in roots:
            ch_parts: list[dict[str, Any]] = []
            if ch["example_text"] or ch["draft_text"]:
                ch_parts.append(
                    {
                        "job": (ch["job"] or ch["text"]).strip() or "Develop this paragraph.",
                        "example_text": ch["example_text"],
                        "draft_text": ch["draft_text"],
                    }
                )
            for blk in ch["prose_blocks"]:
                ch_parts.extend(_prose_block_to_parts(blk))
            for gc in ch["children"]:
                ch_parts.extend(_collect_leaf_parts(gc))
            if not ch_parts:
                ch_parts.append(
                    {
                        "job": (ch["job"] or ch["text"]).strip() or "Develop this paragraph.",
                        "example_text": ch["example_text"],
                        "draft_text": ch["draft_text"],
                    }
                )
            para_job = (ch["job"] or ch["text"]).strip()
            paras_wrapped.append({"job": para_job, "parts": ch_parts})
        sections_out.append(
            {
                "title": f"{len(sections_out) + 1}. {resolved_title}",
                "job": "",
                "paragraphs": paras_wrapped,
            }
        )
    else:
        for r_idx, root in enumerate(roots):
            sec_title = root["text"].strip() or f"{len(sections_out) + 1}. Section {r_idx + 1}"
            if root["kind"] == "number" and root["label"] and not sec_title.startswith(root["label"]):
                sec_title = f"{root['label']} {sec_title}"
            sec_job = root["job"].strip()
            paras_out: list[dict[str, Any]] = []

            if root["prose_blocks"]:
                for blk in root["prose_blocks"]:
                    parts = _prose_block_to_parts(blk)
                    if parts:
                        paras_out.append(
                            {
                                "job": _summarize_paragraph_job(parts, fallback=sec_job if not paras_out else ""),
                                "parts": parts,
                            }
                        )

            children = root["children"]
            if children:
                has_grandchildren = any(
                    ch["children"] or ch["prose_blocks"] or ch["kind"] in explicit_para_kinds
                    for ch in children
                )
                if has_grandchildren:
                    for ch in children:
                        ch_parts: list[dict[str, Any]] = []
                        if ch["example_text"] or ch["draft_text"]:
                            ch_parts.append(
                                {
                                    "job": (ch["job"] or ch["text"]).strip() or "Develop this paragraph.",
                                    "example_text": ch["example_text"],
                                    "draft_text": ch["draft_text"],
                                }
                            )
                        for blk in ch["prose_blocks"]:
                            ch_parts.extend(_prose_block_to_parts(blk))
                        for gc in ch["children"]:
                            ch_parts.extend(_collect_leaf_parts(gc))
                        if not ch_parts:
                            ch_parts.append(
                                {
                                    "job": (ch["job"] or ch["text"]).strip() or "Develop this paragraph.",
                                    "example_text": ch["example_text"],
                                    "draft_text": ch["draft_text"],
                                }
                            )
                        para_job = (ch["job"] or ch["text"]).strip()
                        paras_out.append({"job": para_job, "parts": ch_parts})
                else:
                    # Depth-2 subtree: group children by blank lines into Paragraphs.
                    ch_groups: list[list[dict[str, Any]]] = []
                    for ch in children:
                        if not ch_groups or ch["blank_before"]:
                            ch_groups.append([ch])
                        else:
                            ch_groups[-1].append(ch)
                    for g_idx, grp in enumerate(ch_groups):
                        grp_parts = [
                            {
                                "job": (item["job"] or item["text"]).strip(),
                                "example_text": item["example_text"],
                                "draft_text": item["draft_text"],
                            }
                            for item in grp
                        ]
                        fallback_pjob = sec_job if (g_idx == 0 and sec_job) else ""
                        paras_out.append(
                            {
                                "job": _summarize_paragraph_job(grp_parts, fallback=fallback_pjob),
                                "parts": grp_parts,
                            }
                        )

            if not paras_out:
                paras_out.append(
                    {
                        "job": sec_job or sec_title,
                        "parts": [
                            {
                                "job": sec_job or sec_title,
                                "example_text": root["example_text"],
                                "draft_text": root["draft_text"],
                            }
                        ],
                    }
                )

            sections_out.append(
                {
                    "title": sec_title,
                    "job": sec_job,
                    "paragraphs": paras_out,
                }
            )

    return _normalize_json_tree(
        {
            "title": resolved_title,
            "thesis": thesis,
            "author": author,
            "sections": sections_out,
        }
    )


def export_outline_json(paper_tree: dict[str, Any]) -> str:
    """Serialize a hydrated paper tree into a clean portable JSON outline."""
    payload = {
        "format": "gloss-outline-v1",
        "title": paper_tree.get("title", ""),
        "thesis": paper_tree.get("thesis", ""),
        "author": paper_tree.get("author", ""),
        "sections": [
            {
                "title": sec.get("title", ""),
                "job": sec.get("job", ""),
                "position": sec.get("position", s_idx),
                "paragraphs": [
                    {
                        "job": para.get("job", ""),
                        "position": para.get("position", p_idx),
                        "parts": [
                            {
                                "job": pt.get("job", ""),
                                "example_text": pt.get("example_text", ""),
                                "draft_text": pt.get("draft_text", ""),
                                "sentence_count": pt.get("sentence_count", 0),
                                "position": pt.get("position", pt_idx),
                                "accuracy_status": pt.get("accuracy_status", "ungraded"),
                                "accuracy_summary": pt.get("accuracy_summary", ""),
                            }
                            for pt_idx, pt in enumerate(para.get("parts", []))
                        ],
                    }
                    for p_idx, para in enumerate(sec.get("paragraphs", []))
                ],
            }
            for s_idx, sec in enumerate(paper_tree.get("sections", []))
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
